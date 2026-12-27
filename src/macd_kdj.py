"""
量化策略：MACD + KDJ 扫描
MACD 0 轴判断趋势方向，MACD/KDJ 金叉死叉及 KDJ D 值输出
"""
import os
import pandas as pd
import re
import unicodedata
from datetime import datetime
from tqsdk import TqApi, TqAuth, tafunc
from tqsdk.ta import MACD, KDJ, CCI, EMA, RSI
import pymysql
from dotenv import load_dotenv

load_dotenv()

# 快期账号
TQ_ACCOUNT = os.getenv("TQ_ACCOUNT", "快期模拟")
TQ_PASSWORD = os.getenv("TQ_PASSWORD", "<PASSWORD>")

# MySQL配置
MYSQL_CONFIG = {
    "host": os.getenv("MYSQL_HOST", "localhost"),
    "port": int(os.getenv("MYSQL_PORT", 3306)),
    "user": os.getenv("MYSQL_USERNAME", "root"),
    "password": os.getenv("MYSQL_PASSWORD", ""),
    "database": os.getenv("MYSQL_DATABASE", "cool"),
    "charset": "utf8mb4",
}


def get_mysql_connection():
    """获取 MySQL 数据库连接"""
    return pymysql.connect(**MYSQL_CONFIG)


def fetch_contract_list():
    """从数据库 tianqin_data 表查询品种列表"""
    conn = get_mysql_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute("SELECT id, code, name, remark FROM tianqin_data WHERE status = 1")
            rows = cursor.fetchall()
            return [
                {"id": row[0], "code": row[1], "name": row[2], "remark": row[3]}
                for row in rows
            ]
    except Exception as e:
        print(f"从数据库查询品种列表失败: {e}")
        return []
    finally:
        conn.close()


def get_ma_trend_direction(fast, slow, idx=-1):
    """快线在慢线上方为多头，慢线下方为空头"""

    curr_fast = float(fast.iloc[idx])
    curr_slow = float(slow.iloc[idx])

    return "多头" if curr_fast >= curr_slow else "空头"


def get_trend_direction(dea, idx=-1):
    """dea 在 0 轴上方为多头，0 轴下方为空头"""

    curr_dea = float(dea.iloc[idx])

    return "多头" if curr_dea >= 0 else "空头"


def get_trend_state(diff, dea, idx=-1):
    """根据 MACD 趋势方向和金叉/死叉状态判断当前运行状态

    多头趋势: 金叉返回"主要趋势"，死叉返回"次级折返"
    空头趋势: 死叉返回"主要趋势"，金叉返回"次级折返"
    """

    curr_diff = float(diff.iloc[idx])
    curr_dea = float(dea.iloc[idx])
    is_golden_cross = curr_diff >= curr_dea

    if curr_dea >= 0:
        return "主要趋势" if curr_diff >= curr_dea else "次级折返"
    else:
        return "主要趋势" if curr_diff <= curr_dea else "次级折返"


def get_cross_signal(fast, slow, idx=-1):
    """判断快慢线金叉或死叉（优先识别最新 K 线上的交叉事件）"""

    curr_fast = float(fast.iloc[idx])
    curr_slow = float(slow.iloc[idx])

    return "金叉" if curr_fast >= curr_slow else "死叉"


def format_market_time(quote, klines=None):
    """取行情最新时间：优先 quote.datetime（交易所发出时间），兜底最后一根 K 线时间"""
    dt = getattr(quote, "datetime", "")
    if isinstance(dt, str) and dt.strip():
        return dt.strip()[:19]
    if klines is not None and len(klines) > 0:
        try:
            ts = int(klines["datetime"].iloc[-1])
            return datetime.fromtimestamp(ts / 1e9).strftime("%Y-%m-%d %H:%M:%S")
        except (ValueError, TypeError, OverflowError):
            pass
    return ""


def get_rsi_50_cross(rsi_series, klines, level=50):
    """基于最后两根已收盘日线判断 RSI 是否刚穿越 50

    tqsdk 日线最后一根在盘中为未收盘 bar，需跳过后再取相邻两根；
    bar 的 datetime 为起始时间（当日 00:00），15:00 收盘。
    """
    now = datetime.now()
    last_bar_time = datetime.fromtimestamp(int(klines["datetime"].iloc[-1]) / 1e9)
    offset = 1 if (now - last_bar_time).total_seconds() < 15 * 3600 else 0
    curr_idx = -1 - offset
    prev_idx = curr_idx - 1

    if len(rsi_series) < abs(prev_idx):
        return ""

    curr = float(rsi_series.iloc[curr_idx])
    prev = float(rsi_series.iloc[prev_idx])
    if prev < level and curr >= level:
        return "up"
    if prev > level and curr <= level:
        return "down"
    return ""


def analyze_trend(api, main_symbol):
    """分析单个合约的 MACD / KDJ 指标"""
    try:
        # 获取合约实际名称（如"黄金2512"）
        quote = api.get_quote(main_symbol)
        contract_name = quote.instrument_name if hasattr(quote, "instrument_name") and quote.instrument_name else ""
        # 主力合约代码（不含交易所代码），如 main_symbol="DCE.p2701" -> "p2701"
        contract_code = main_symbol.split(".", 1)[-1] if "." in main_symbol else main_symbol

        # 周线
        week_klines = api.get_kline_serial(main_symbol, 60 * 60 * 24 * 7, 200)
        week_macd = MACD(week_klines, 12, 26, 9)
        week_kdj = KDJ(week_klines, 9, 3, 3)
        week_ema20 = EMA(week_klines, 20)["ema"]
        week_ema60 = EMA(week_klines, 60)["ema"]
        week_trend_direction = get_trend_direction(week_macd["dea"])
        week_trend_direction2 = get_ma_trend_direction(week_ema20, week_ema60)
        week_trend_state = get_trend_state(week_macd["diff"], week_macd["dea"])
        week_kdj_signal = get_cross_signal(week_kdj["k"], week_kdj["d"])
        week_kdj_k_value = float(week_kdj["k"].iloc[-1])
        week_kdj_d_value = float(week_kdj["d"].iloc[-1])
        week_kdj_j_value = float(week_kdj["j"].iloc[-1])

        # 日线
        day_klines = api.get_kline_serial(main_symbol, 60 * 60 * 24, 200)
        current_price = float(day_klines["close"].iloc[-1])
        day_macd = MACD(day_klines, 12, 26, 9)
        day_kdj = KDJ(day_klines, 9, 3, 3)
        day_rsi = RSI(day_klines, 14)
        day_cci = CCI(day_klines, 60)
        day_ema20 = EMA(day_klines, 20)["ema"]
        day_ema60 = EMA(day_klines, 60)["ema"]
        day_trend_direction = get_trend_direction(day_macd["dea"])
        day_trend_direction2 = get_ma_trend_direction(day_ema20, day_ema60)
        day_trend_state = get_trend_state(day_macd["diff"], day_macd["dea"])
        day_kdj_signal = get_cross_signal(day_kdj["k"], day_kdj["d"])
        day_kdj_k_value = float(day_kdj["k"].iloc[-1])
        day_kdj_d_value = float(day_kdj["d"].iloc[-1])
        day_kdj_j_value = float(day_kdj["j"].iloc[-1])
        day_rsi_value = float(day_rsi["rsi"].iloc[-1])
        day_rsi_cross = get_rsi_50_cross(day_rsi["rsi"], day_klines)
        day_cci_value = float(day_cci["cci"].iloc[-1])

        # 1小时线
        hour_klines = api.get_kline_serial(main_symbol, 60 * 60, 500)
        hour_ema60 = EMA(hour_klines, 60)["ema"]
        hour_ema334 = EMA(hour_klines, 334)["ema"]
        hour_cci = CCI(hour_klines, 60)
        hour_trend_direction = get_ma_trend_direction(hour_ema60, hour_ema334)
        hour_cci_value = float(hour_cci["cci"].iloc[-1])

        return {
            "main_symbol": main_symbol,
            "contract_code": contract_code,
            "contract_name": contract_name,
            "price": current_price,
            "week_trend_direction": week_trend_direction,
            "week_trend_direction2": week_trend_direction2,
            "week_trend_state": week_trend_state,
            "week_kdj_signal": week_kdj_signal,
            "week_kdj_k_value": round(week_kdj_k_value, 2),
            "week_kdj_d_value": round(week_kdj_d_value, 2),
            "week_kdj_j_value": round(week_kdj_j_value, 2),
            "day_trend_direction": day_trend_direction,
            "day_trend_direction2": day_trend_direction2,
            "day_trend_state": day_trend_state,
            "day_kdj_signal": day_kdj_signal,
            "day_kdj_k_value": round(day_kdj_k_value, 2),
            "day_kdj_d_value": round(day_kdj_d_value, 2),
            "day_kdj_j_value": round(day_kdj_j_value, 2),
            "day_rsi_value": round(day_rsi_value, 2),
            "day_rsi_cross": day_rsi_cross,
            "day_cci_value": round(day_cci_value, 2),
            "hour_trend_direction": hour_trend_direction,
            "hour_cci_value": round(hour_cci_value, 2),
            "market_time": format_market_time(quote, hour_klines),
            "status": "完成",
        }

    except Exception as e:
        return {
            "main_symbol": main_symbol,
            "contract_code": main_symbol.split(".", 1)[-1] if "." in main_symbol else main_symbol,
            "contract_name": "",
            "status": "错误",
            "error": str(e),
        }


def remove_numbers_from_contract(contract):
    """去掉合约代码中的数字，只保留字母部分"""
    return re.sub(r"\d+", "", contract)


def save_to_mysql(results):
    """将分析结果更新到 MySQL tianqin_data 表（按 code 更新）"""
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    conn = get_mysql_connection()
    try:
        with conn.cursor() as cursor:
            sql = """
                UPDATE tianqin_data SET
                    marketTime = %s,
                    mainSymbol = %s,
                    contractCode = %s,
                    contractName = %s,
                    price = %s,
                    weekTrendDirection = %s,
                    weekTrendDirection2 = %s,
                    weekTrendState = %s,
                    weekKdjSignal = %s,
                    weekKdjKValue = %s,
                    weekKdjDValue = %s,
                    weekKdjJValue = %s,
                    dayTrendDirection = %s,
                    dayTrendDirection2 = %s,
                    dayTrendState = %s,
                    dayKdjSignal = %s,
                    dayKdjKValue = %s,
                    dayKdjDValue = %s,
                    dayKdjJValue = %s,
                    dayRsiValue = %s,
                    dayRsiCross = %s,
                    dayCciValue = %s,
                    hourTrendDirection = %s,
                    hourCciValue = %s
                WHERE code = %s
            """
            values = []
            for r in results:
                values.append((
                    r.get("market_time") or now,
                    r.get("main_symbol", ""),
                    r.get("contract_code", ""),
                    r.get("contract_name", ""),
                    round(float(r.get("price", 0)), 2),
                    r.get("week_trend_direction", ""),
                    r.get("week_trend_direction2", ""),
                    r.get("week_trend_state", ""),
                    r.get("week_kdj_signal", ""),
                    round(float(r.get("week_kdj_k_value", 0)), 2),
                    round(float(r.get("week_kdj_d_value", 0)), 2),
                    round(float(r.get("week_kdj_j_value", 0)), 2),
                    r.get("day_trend_direction", ""),
                    r.get("day_trend_direction2", ""),
                    r.get("day_trend_state", ""),
                    r.get("day_kdj_signal", ""),
                    round(float(r.get("day_kdj_k_value", 0)), 2),
                    round(float(r.get("day_kdj_d_value", 0)), 2),
                    round(float(r.get("day_kdj_j_value", 0)), 2),
                    round(float(r.get("day_rsi_value", 0)), 2),
                    r.get("day_rsi_cross", ""),
                    round(float(r.get("day_cci_value", 0)), 2),
                    r.get("hour_trend_direction", ""),
                    round(float(r.get("hour_cci_value", 0)), 2),
                    r.get("code", ""),
                ))
            cursor.executemany(sql, values)
        conn.commit()
        print(f"  MySQL 更新成功: {len(results)} 条记录 -> tianqin_data")
    except Exception as e:
        conn.rollback()
        print(f"  MySQL 更新失败: {e}")
    finally:
        conn.close()


def _display_width(text):
    """字符串在等宽终端中的显示宽度（全角/宽字符计为2）"""
    return sum(
        2 if unicodedata.east_asian_width(ch) in ("F", "W") else 1
        for ch in str(text)
    )


def _pad_text(text, width, align="left"):
    """在指定宽度内对齐文本（默认左对齐）"""
    text = str(text)
    padding = width - _display_width(text)
    if padding <= 0:
        return text
    if align == "right":
        return " " * padding + text
    return text + " " * padding


def print_aligned_table(df, col_align=None, sep="  "):
    """打印列对齐的表格（兼容中文等宽字符）"""
    if col_align is None:
        col_align = {}
    columns = list(df.columns)
    data = [list(row) for row in df.itertuples(index=False, name=None)]

    widths = []
    for i, col in enumerate(columns):
        default_align = "right" if df[col].dtype.kind in "iufc" else "left"
        align = col_align.get(col, default_align)
        max_w = _display_width(col)
        for row in data:
            max_w = max(max_w, _display_width(row[i]))
        widths.append((max_w, align))

    print(sep.join(_pad_text(col, widths[i][0]) for i, col in enumerate(columns)))
    for row in data:
        print(sep.join(
            _pad_text(row[i], widths[i][0], widths[i][1])
            for i in range(len(columns))
        ))


def find_main_symbols(all_cont_quotes, contract_list):
    """根据品种 code 前缀从 all_cont_quotes 中查找主力合约代码 mainSymbol

    Args:
        all_cont_quotes: api.query_cont_quotes() 返回的全部主力合约列表
        contract_list: 从数据库加载的品种列表，每项含 code/name

    Returns:
        dict: {code: mainSymbol} 映射
    """
    matched = {}

    # 将 all_cont_quotes 统一为合约代码列表
    if isinstance(all_cont_quotes, dict):
        contract_list_all = []
        for key, value in all_cont_quotes.items():
            if isinstance(value, str) and "." in value:
                contract_list_all.append(value)
            elif isinstance(key, str) and "." in key:
                contract_list_all.append(key)
    elif isinstance(all_cont_quotes, list):
        contract_list_all = all_cont_quotes
    else:
        try:
            contract_list_all = list(all_cont_quotes) if hasattr(all_cont_quotes, "__iter__") else []
        except Exception:
            contract_list_all = []

    for item in contract_list:
        code = item["code"]
        name = item["name"]
        prefix_clean = remove_numbers_from_contract(code)
        matches = []
        for contract in contract_list_all:
            if not isinstance(contract, str):
                continue
            contract_clean = remove_numbers_from_contract(contract)
            if contract_clean == prefix_clean:
                matches.append(contract)

        if matches:
            main_symbol = matches[0]
            matched[code] = main_symbol
            print(f"  ✅ {code} ({name}) -> {main_symbol}")
        else:
            print(f"  ⚠ 警告: 未找到匹配 {code} ({name}) 的合约")

    return matched


def scan_contracts(api, contract_list, main_symbol_map):
    """扫描多个合约的 MACD / KDJ 指标

    Args:
        api: TqApi 实例
        contract_list: 从数据库加载的品种列表
        main_symbol_map: {code: mainSymbol} 映射

    Returns:
        list: 分析结果列表
    """
    results = []

    for item in contract_list:
        code = item["code"]
        name = item["name"]
        main_symbol = main_symbol_map.get(code)
        if not main_symbol:
            continue

        print(f"正在分析: {main_symbol} ({name})")
        result = analyze_trend(api, main_symbol)
        result["code"] = code
        result["name"] = name
        results.append(result)

        if result.get("status") == "完成":
            print(
                f"  ✅ 周趋势: {result['week_trend_direction']} | 周状态: {result['week_trend_state']} | "
                f"日趋势: {result['day_trend_direction']} | 日状态: {result['day_trend_state']} | "
                f"小时趋势: {result['hour_trend_direction']} | 小时CCI: {result['hour_cci_value']:.2f}"
            )
        elif result.get("status") == "错误":
            print(f"  ❌ 错误: {result.get('error', '未知错误')}")

    return results


def main():
    """主函数"""
    # 从数据库加载品种列表
    contract_list = fetch_contract_list()
    if not contract_list:
        print("未从数据库加载到品种列表，请检查 tianqin_data 表")
        return
    print(f"已从数据库加载 {len(contract_list)} 个品种\n")

    api = TqApi(auth=TqAuth(TQ_ACCOUNT, TQ_PASSWORD))

    try:
        print("等待API连接建立...")
        print("API连接已建立\n")

        # 获取全部主力合约列表
        all_cont_quotes = api.query_cont_quotes()

        # 根据品种 code 前缀查找主力合约代码 mainSymbol
        main_symbol_map = find_main_symbols(all_cont_quotes, contract_list)

        if not main_symbol_map:
            print("\n未找到任何匹配的合约，请检查品种代码是否正确")
            return

        print(f"\n共找到 {len(main_symbol_map)} 个匹配的合约")
        print("\n" + "=" * 80)
        print("MACD + KDJ 分析")
        print("=" * 80)

        # 遍历品种列表，通过 mainSymbol 分析数据
        results = scan_contracts(api, contract_list, main_symbol_map)

        ok_results = [r for r in results if r.get("status") == "完成"]

        print("\n" + "=" * 80)
        print("分析结果汇总")
        print("=" * 80)

        if ok_results:
            print(f"\n共 {len(ok_results)} 个合约分析完成:\n")

            df_data = []
            for r in ok_results:
                df_data.append({
                    "品种代码": r["code"],
                    "品种名称": r.get("name", ""),
                    "主力合约": r.get("main_symbol", ""),
                    "合约代码": r.get("contract_code", ""),
                    "合约名称": r.get("contract_name", ""),
                    "当前价格": r.get("price", 0),
                    "周趋势方向": r.get("week_trend_direction", ""),
                    "周趋势方向2": r.get("week_trend_direction2", ""),
                    "周当前状态": r.get("week_trend_state", ""),
                    "周KDJ信号": r.get("week_kdj_signal", ""),
                    "周KDJ-K值": r.get("week_kdj_k_value", 0),
                    "周KDJ-D值": r.get("week_kdj_d_value", 0),
                    "周KDJ-J值": r.get("week_kdj_j_value", 0),
                    "日趋势方向": r.get("day_trend_direction", ""),
                    "日趋势方向2": r.get("day_trend_direction2", ""),
                    "日当前状态": r.get("day_trend_state", ""),
                    "日KDJ信号": r.get("day_kdj_signal", ""),
                    "日KDJ-K值": r.get("day_kdj_k_value", 0),
                    "日KDJ-D值": r.get("day_kdj_d_value", 0),
                    "日KDJ-J值": r.get("day_kdj_j_value", 0),
                    "日RSI值": r.get("day_rsi_value", 0),
                    "日RSI穿越": r.get("day_rsi_cross", ""),
                    "日CCI值": r.get("day_cci_value", 0),
                    "小时趋势方向": r.get("hour_trend_direction", ""),
                    "小时CCI值": r.get("hour_cci_value", 0),
                    "行情时间": r.get("market_time", ""),
                })

            df_all = pd.DataFrame(df_data)

            # 打印表格到控制台
            print_aligned_table(
                df_all,
                col_align={"当前价格": "right"},
            )

            # 保存到 MySQL（UPDATE 更新）
            save_to_mysql(ok_results)
        else:
            print("\n当前无成功分析的合约")

        errors = sum(1 for r in results if r.get("status") == "错误")
        print(f"\n扫描完成: 共 {len(results)} 个品种，成功 {len(ok_results)} 个，错误 {errors} 个")

    except Exception as e:
        print(f"发生错误: {e}")
        import traceback
        traceback.print_exc()
    finally:
        api.close()
        print("\nAPI连接已关闭")


if __name__ == "__main__":
    main()
