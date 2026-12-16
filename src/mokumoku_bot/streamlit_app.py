import asyncio
import math
import os
from html import escape
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo
from typing import List

import pandas as pd
import plotly.express as px
import pytz
import streamlit as st
from dotenv import load_dotenv

from mokumoku_bot.db.conn import get_db_session
from mokumoku_bot.discord_bot import END_CMD, START_CMD
from mokumoku_bot.model.history import History
from mokumoku_bot.utils import get_all_histories, init_history

# ---------- 定数（閾値はここで調整） ----------
LV_H = 10.0  # 1レベル = 10時間
RIVAL_MAX_GAP = 100.0  # ライバル差を表示する上限(h)
TITLE_EMPHASIS_H = 10.0  # 次称号を強調する残り時間(h)
LONG_SESSION_H = 8.0  # イベント抑制対象のセッション長(h)超
COMEBACK_DAYS = 7  # おかえり判定の空白日数
SELF_BEST_MIN_DAYS = 14  # 自己ベスト判定に必要な過去参戦日数
TEAM_STEP_H = 100.0  # 共同目標の小節目
TEAM_BIG_STEP_H = 500.0  # 共同目標の大目標刻み
USER_COLORS = ["#91abde", "#86c3a7", "#b5a1d9", "#da9eb5", "#b5c198", "#bbac9e"]
EPS = 1e-9  # 浮動小数点誤差の許容値
AURA_NAMES = ["通常", "点火", "燃焼", "覚醒", "超覚醒"]
MEDALS = {1: "🥇", 2: "🥈", 3: "🥉"}


def aggregate_time_intervals(
    data: List[History],
):
    """datetime型のデータから稼働時間を集計"""
    last_start_dict = {}
    intervals = []

    for d in data:
        action, key, time = d.cmd, d.user_name, d.created_at

        # 時間をUTC -> JSTにノーマライズ
        time = pytz.timezone("Asia/Tokyo").normalize(pytz.UTC.localize(time))

        if action == START_CMD:
            last_start_dict[key] = time

        elif action == END_CMD:
            if key in last_start_dict:
                start_time = last_start_dict.pop(key)
                duration = (time - start_time).total_seconds() / 3600  # 時間単位

                # --- データの齟齬対策 ---
                # 1回の作業が24時間を超える場合は、押し忘れとみなして除外（または警告）
                if 0 < duration < 24:
                    intervals.append(
                        {
                            "key": key,
                            "start": start_time,
                            "end": time,
                            "duration_hours": duration,
                            "date": start_time.date(),
                            "month": start_time.strftime("%Y-%m"),
                        }
                    )
                else:
                    # ここでログを出したり、異常値としてスキップ
                    print(f"異常な継続時間を検知し除外: {key} ({duration:.1f} hours)")

    return intervals


# ---------- 純関数（表示用派生データ） ----------
def title_for(total_h: float) -> str:
    """称号判定（累積時間のみ）。500h超は100hごとに★、1000hで覇王。"""
    total_h += EPS
    if total_h >= 1000:
        stars = int((total_h - 1000) // 100)
        return "🌌 千時間の覇王" + (f" ★{stars}" if stars else "")
    if total_h >= 500:
        stars = int((total_h - 500) // 100)
        return "👑 もくもくの神" + (f" ★{stars}" if stars else "")
    if total_h >= 200:
        return "🔥 朝活の鬼"
    if total_h >= 100:
        return "💎 もくもくマスター"
    if total_h >= 50:
        return "🚀 もくもく戦士"
    if total_h >= 10:
        return "🌱 もくもく見習い"
    return "🐣 ひよっこ"


def next_title(total_h: float):
    """次の称号と残り時間(h)を返す。"""
    thresholds = [10, 50, 100, 200] + list(range(500, 1000000, 100))
    for t in thresholds:
        if total_h + EPS < t:
            return title_for(float(t)), t - total_h
    return title_for(total_h), 0.0


def level_of(total_h: float) -> int:
    return int((total_h + EPS) // LV_H)


def fmt_total_h(hours: float) -> str:
    """総時間表示。判定と矛盾しないよう切り捨て1桁。"""
    return f"{math.floor((hours + EPS) * 10) / 10:.1f}"


def fmt_duration(hours: float) -> str:
    """実績表示。1h未満は切り捨て分表示（最低1分）、以上は切り捨て1桁。"""
    if hours <= 0:
        return "0分"
    if hours + EPS < 1:
        return f"{max(1, math.floor((hours + EPS) * 60))}分"
    return f"{fmt_total_h(hours)}時間"


def fmt_remaining(hours: float) -> str:
    """残り時間。切り上げ・最低1分（「あと0分」を出さない）。"""
    minutes = max(1, math.ceil((hours - EPS) * 60))
    h, m = divmod(minutes, 60)
    if h and m:
        return f"{h}時間{m}分"
    if h:
        return f"{h}時間"
    return f"{m}分"


def current_streak(dates: set, today: date) -> int:
    """今日または昨日から遡る連続参加日数"""
    start = today if today in dates else today - timedelta(days=1)
    streak = 0
    d = start
    while d in dates:
        streak += 1
        d -= timedelta(days=1)
    return streak


def aura_stage(days7: int) -> int:
    """直近7暦日の参戦日数 -> オーラ段階0-4"""
    if days7 >= 7:
        return 4
    if days7 >= 5:
        return 3
    if days7 >= 3:
        return 2
    if days7 >= 1:
        return 1
    return 0


def min_ranks(totals: dict) -> dict:
    """同点同順位（1,2,2,4）の順位を返す。"""
    return {
        k: 1 + sum(1 for v in totals.values() if v > total + EPS)
        for k, total in totals.items()
    }


def detect_events(df: pd.DataFrame, today: date) -> list:
    """今日発生した祝福イベントを検知する純関数。

    昨日終了時点の累積（date < today）と現在の累積を比較する。
    戻り値: [{id, grade(S/A), priority, name(None=全体), text}] 最大3件。
    """
    if df.empty:
        return []
    before = df[df["date"] < today]
    today_df = df[df["date"] == today]
    if today_df.empty:
        return []

    totals_before = before.groupby("key")["duration_hours"].sum().to_dict()
    totals_now = df[df["date"] <= today].groupby("key")["duration_hours"].sum().to_dict()
    ranks_before = min_ranks(totals_before)
    ranks_now = min_ranks(totals_now)
    long_users = set(today_df[today_df["duration_hours"] > LONG_SESSION_H]["key"])
    today_users = set(today_df["key"])

    events = []

    # 全員集合（直近30暦日の参戦者全員が今日参戦、3人以上）
    members30 = set(df[(df["date"] >= today - timedelta(days=29)) & (df["date"] <= today)]["key"])
    if len(members30) >= 3 and members30 <= today_users:
        yesterday = today - timedelta(days=1)
        members_prev = set(
            df[(df["date"] >= today - timedelta(days=30)) & (df["date"] <= yesterday)][
                "key"
            ]
        )
        yesterday_users = set(df[df["date"] == yesterday]["key"])
        repeated = len(members_prev) >= 3 and members_prev <= yesterday_users
        events.append(
            {
                "id": f"all:{today.isoformat()}",
                "grade": "A" if repeated else "S",
                "priority": 0,
                "name": None,
                "kind": "all",
                "text": "全員集合",
            }
        )

    for user in today_users:
        if user in long_users:
            continue  # 8h超セッションを含むユーザーの個人イベントは抑制
        total_now = totals_now[user]
        candidates = []
        if user not in totals_before:
            candidates.append(
                (6, "A", f"new:{user}:{today.isoformat()}", "new", "はじめてのもくもく")
            )
        else:
            total_before = totals_before[user]
            if title_for(total_now) != title_for(total_before):
                candidates.append(
                    (
                        1,
                        "S",
                        f"title:{user}:{title_for(total_now)}",
                        "title",
                        f"{title_for(total_now)} に昇格",
                    )
                )
            if ranks_now[user] < ranks_before[user]:
                candidates.append(
                    (
                        2,
                        "S",
                        f"rank:{user}:{ranks_now[user]}:{today.isoformat()}",
                        "rank",
                        f"{ranks_now[user]}位に浮上",
                    )
                )
            if level_of(total_now) > level_of(total_before):
                candidates.append(
                    (
                        3,
                        "A",
                        f"lv:{user}:{level_of(total_now)}",
                        "lv",
                        f"Lv.{level_of(total_now)} 到達",
                    )
                )
            user_before = before[before["key"] == user]
            past_days = user_before["date"].nunique()
            if past_days >= SELF_BEST_MIN_DAYS:
                best_before = user_before.groupby("date")["duration_hours"].sum().max()
                today_total = today_df[today_df["key"] == user][
                    "duration_hours"
                ].sum()
                if today_total > best_before + EPS:
                    candidates.append(
                        (
                            4,
                            "A",
                            f"best:{user}:{today.isoformat()}",
                            "best",
                            "1日の自己ベスト更新",
                        )
                    )
            last_date = user_before["date"].max()
            if last_date <= today - timedelta(days=COMEBACK_DAYS + 1):
                candidates.append(
                    (5, "A", f"back:{user}:{today.isoformat()}", "back", "おかえり。")
                )
        if candidates:
            priority, grade, event_id, kind, text = min(candidates)
            events.append(
                {
                    "id": event_id,
                    "grade": grade,
                    "priority": priority,
                    "name": user,
                    "kind": kind,
                    "text": text,
                }
            )

    events.sort(key=lambda e: (e["priority"], e["name"] or ""))
    return events[:3]


def period_ranking(df: pd.DataFrame, start: date, end: date) -> pd.DataFrame:
    """期間内（開始日基準、両端含む）のユーザー別合計と参戦日集合。"""
    period = df[(df["date"] >= start) & (df["date"] <= end)]
    if period.empty:
        return pd.DataFrame(columns=["key", "total_h", "days"])
    grouped = period.groupby("key").agg(
        total_h=("duration_hours", "sum"), days=("date", lambda s: set(s))
    )
    result = grouped.reset_index().sort_values("total_h", ascending=False)
    ranks = min_ranks(dict(zip(result["key"], result["total_h"])))
    result["rank"] = [ranks[k] for k in result["key"]]
    return result.reset_index(drop=True)


def badges_for(total_h, count, streak, distinct_days, days7) -> list:
    badges = []
    if streak >= 7:
        badges.append("7日連続")
    if count >= 30:
        badges.append("もくもく30回")
    for threshold in (100, 300, 500):
        if total_h + EPS >= threshold:
            badges.append(f"累計{threshold}時間")
    if distinct_days >= 100:
        badges.append("参戦100日")
    if days7 >= 5:
        badges.append("直近7日で5日参戦")
    return badges


def remaining_minutes(hours: float) -> int:
    """残り時間を表示と同じ切り上げ分（最低1分）で返す。予告判定と共有。"""
    return max(1, math.ceil((hours - EPS) * 60))


def yokoku_stage(remain_min: int) -> str:
    """予告段階。60分=緑/15分=赤/5分=金（境界含む）。"""
    if remain_min <= 5:
        return "gold"
    if remain_min <= 15:
        return "red"
    if remain_min <= 60:
        return "green"
    return "normal"


def fmt_today_plus(hours: float) -> str:
    """今日の増分表記。分は切り捨て（最低1分）。"""
    minutes = max(1, math.floor((hours + EPS) * 60))
    h, m = divmod(minutes, 60)
    if h:
        return f"今日 +{h}時間{m}分" if m else f"今日 +{h}時間"
    return f"今日 +{m}分"


def fmt_floor_duration(hours: float) -> str:
    """今日の記録用。分は切り捨て（最低1分）、1h未満は分表示。"""
    minutes = max(1, math.floor((hours + EPS) * 60))
    h, m = divmod(minutes, 60)
    if h:
        return f"{h}時間{m}分" if m else f"{h}時間"
    return f"{m}分"


def short_title(title: str) -> str:
    """称号の短縮形（予告の統合表示用）。絵文字と冗長部を落とす。"""
    text = title.split(" ", 1)[-1] if " " in title else title
    return text.replace("もくもくの神", "神").replace("千時間の覇王", "覇王")


def neon_fig(fig, bar_color=None):
    if bar_color:
        fig.update_traces(marker_color=bar_color)
    fig.update_layout(
        template="plotly_dark",
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="rgba(0,0,0,0)",
        font=dict(color="#aabbd2", size=14),
        xaxis=dict(gridcolor="#263851"),
        yaxis=dict(gridcolor="#263851"),
    )
    return fig


def esc(value) -> str:
    """HTMLエスケープ＋改行除去（改行なし1ブロック保証）。"""
    return escape(str(value)).replace("\n", " ").replace("\r", " ")


def md_escape(value) -> str:
    """Streamlitラベル（Markdown解釈）用のエスケープ。"""
    text = str(value).replace("\n", " ").replace("\r", " ")
    for ch in "\\`*_{}[]()#+-.!|<>~":
        text = text.replace(ch, "\\" + ch)
    return text


# ---------- HTMLビルダー（改行なし1ブロック、名前はescape済みのみ埋め込む） ----------
def today_panel_html(today, today_df, order, colors):
    weekday = "月火水木金土日"[today.weekday()]
    date_label = f"{today.month}月{today.day}日({weekday})"
    if today_df.empty:
        return (
            f'<div class="lcd-wrap"><div class="lcd"><div class="lcd-date">{date_label}</div>'
            f'<div class="lcd-empty">今日の記録はこれから</div>'
            f'<div class="panel-note">今日始めて、終えた分を集計</div></div></div>'
        )
    per_user = today_df.groupby("key")["duration_hours"].sum().to_dict()
    lamps = "".join(
        f'<span class="lamp-item"><span class="lamp" style="background:{colors[u]}"></span>'
        f'<span class="lamp-name">{esc(u)}</span>'
        f'<span class="lamp-time">{fmt_floor_duration(per_user[u])}</span></span>'
        for u in order
        if u in per_user
    )
    n = len(per_user)
    total = today_df["duration_hours"].sum()
    last_end = today_df["end"].max()
    lamps_cls = "lamps lamps-2col" if n == 4 else "lamps"
    if total + EPS < 1:
        total_html = f'<span class="lcd-total">{max(1, math.floor((total + EPS) * 60))}</span><span class="lcd-unit">分</span>'
    else:
        total_html = f'<span class="lcd-total">{fmt_total_h(total)}</span><span class="lcd-unit">時間</span>'
    return (
        f'<div class="lcd-wrap"><div class="lcd"><div class="lcd-date">{date_label}</div>'
        f'<div class="lcd-main">今日は{n}人で {total_html}</div>'
        f'<div class="{lamps_cls}">{lamps}</div>'
        f'<div class="panel-note">今日始めて、終えた分を集計 / 最後の記録 {last_end.strftime("%H:%M")}</div></div></div>'
    )


def events_html(events, animate_id=None, delay=False):
    """S級はカットイン帯、A級は静止帯。animate_idの1件だけ動かす。"""
    if not events:
        return ""
    banners = []
    for e in events:
        name_part = f"{esc(e['name'])}さん、" if e["name"] else ""
        if e["grade"] != "S":
            banners.append(
                f'<div class="event-a">{name_part}{esc(e["text"])}</div>'
            )
            continue
        animate = e["id"] == animate_id
        cls = "cutin"
        if animate and e.get("kind") in ("all", "title"):
            cls += " cutin-rainbow"
        if animate:
            cls += " cutin-anim"
            if delay:
                cls += " cutin-delay"
        if e.get("kind") == "all":
            headline = (
                '<span class="moku moku-l">もく</span>'
                '<span class="moku moku-r">もく</span>'
            )
            sub = "全員集合"
        elif e.get("kind") == "title":
            headline = esc(e["text"].replace(" に昇格", ""))
            sub = f"{name_part}称号昇格"
        else:
            headline = esc(e["text"])
            sub = name_part.rstrip("、")
        banners.append(
            f'<div class="{cls}"><div class="cutin-bg" aria-hidden="true"></div>'
            f'<div class="cutin-headline">{headline}</div>'
            f'<div class="cutin-sub">{sub}</div></div>'
        )
    return "".join(banners)


def team_goal_html(team_total: float):
    adjusted = team_total + EPS
    next_step = (math.floor(adjusted / TEAM_STEP_H) + 1) * TEAM_STEP_H
    prev_step = next_step - TEAM_STEP_H
    progress = min(99.0, (adjusted - prev_step) / TEAM_STEP_H * 100)
    big_goal = (math.floor(adjusted / TEAM_BIG_STEP_H) + 1) * TEAM_BIG_STEP_H
    if big_goal <= next_step:
        big_goal += TEAM_BIG_STEP_H
    return (
        f'<div class="team"><div class="team-head"><span class="team-label">みんなで累計</span>'
        f'<span class="team-total">{fmt_duration(team_total)}</span></div>'
        f'<div class="xp-bar team-bar"><div class="xp-fill team-fill" style="width:{progress:.1f}%"></div></div>'
        f'<div class="panel-note">次の節目 {int(next_step)}時間まであと{fmt_remaining(next_step - team_total)}'
        f' / 大目標 {int(big_goal)}時間まであと{fmt_remaining(big_goal - team_total)}</div></div>'
    )


def fighter_cards_html(ranking, colors):
    cards = []
    totals = list(ranking["total_h"])
    for i, r in enumerate(ranking.itertuples()):
        total = r.total_h
        lv = level_of(total)
        progress = (total + EPS) % LV_H
        today_seg = min(r.today_h, progress)
        base_seg = progress - today_seg
        if progress > 0:
            scale = min(1.0, (LV_H * 0.99) / progress) if progress >= LV_H * 0.99 else 1.0
            base_seg *= scale
            today_seg *= scale
        next_lv_remain = (lv + 1) * LV_H - total
        remain_min = remaining_minutes(next_lv_remain)
        stage_y = yokoku_stage(remain_min)
        nt_name, nt_remain = next_title(total)
        # 次Lvと次称号の到達点が一致したら残量は一度だけ
        remain_html = f'<span class="remain">{esc(fmt_remaining(next_lv_remain))}</span>'
        if abs(nt_remain - next_lv_remain) <= EPS:
            yokoku_html = (
                f"あと{remain_html}で Lv.{lv + 1}・"
                f'<span class="title-hot">{esc(short_title(nt_name))}</span>'
            )
            next_title_part = ""
        else:
            yokoku_html = f"あと{remain_html}で Lv.{lv + 1}"
            nt_cls = "next-title hot" if nt_remain <= TITLE_EMPHASIS_H + EPS else "next-title"
            next_title_part = (
                f'<span class="{nt_cls}">次は{esc(nt_name)}まであと{fmt_remaining(nt_remain)}</span>'
            )
        rival_part = ""
        above = [t for t in totals if t > total + EPS]
        if above:
            gap = min(above) - total
            if gap <= RIVAL_MAX_GAP + EPS:
                rival_part = f'<span class="rival">上との差 {fmt_remaining(gap)}</span>'
        medal = MEDALS.get(r.rank, f"{r.rank}位")
        rank_cls = "medal rank-1" if r.rank == 1 else "medal"
        stage = aura_stage(r.days7)
        aura_len = [0, 8, 16, 24, 32][stage]
        streak_part = (
            f'<span class="streak">🔥{int(r.streak)}日連続</span>' if r.streak > 0 else ""
        )
        today_part = (
            f'<span class="today-plus">{fmt_today_plus(r.today_h)}</span>'
            if r.today_h > 0
            else ""
        )
        total_label = fmt_duration(total)
        cards.append(
            f'<div class="fighter">'
            f'<div class="fighter-head"><span class="{rank_cls}">{medal}</span>'
            f'<span class="fighter-name">{esc(r.key)}</span>'
            f'<span class="fighter-hours">{total_label}</span></div>'
            f'<div class="fighter-title">{esc(r.title)}'
            f'<span class="aura-label"><span class="aura-line" style="width:{aura_len}px"></span>{AURA_NAMES[stage]}</span></div>'
            f'<div class="xp-row"><span class="lv">Lv.{lv}</span>{today_part}</div>'
            f'<div class="xp-bar"><div class="xp-fill" style="width:{min(99.0, base_seg / LV_H * 100):.1f}%"></div>'
            + (
                f'<div class="xp-fill xp-today{" has-sep" if base_seg > EPS else ""}" style="width:{today_seg / LV_H * 100:.2f}%"></div>'
                if today_seg > EPS
                else ""
            )
            + (
                f'<div class="xp-marker marker-{stage_y}" style="left:{min(99.0, (base_seg + today_seg) / LV_H * 100):.1f}%"></div>'
                if stage_y != "normal"
                else ""
            )
            + "</div>"
            f'<div class="yokoku yokoku-{stage_y}">{yokoku_html}</div>'
            f'<div class="fighter-sub">{next_title_part}{streak_part}{rival_part}</div></div>'
        )
    return f'<div class="fighter-grid">{"".join(cards)}</div>'


def period_rows_html(period, colors, week_start=None, today=None, empty_label="今週の記録はこれから"):
    if period.empty:
        return f'<div class="period-empty">{esc(empty_label)}</div>'
    max_h = period["total_h"].max()
    max_days = max(len(d) for d in period["days"]) if week_start else 0
    rows = []
    for r in period.itertuples():
        medal = MEDALS.get(r.rank, f"{r.rank}位")
        width = r.total_h / max_h * 100 if max_h > 0 else 0
        king = (
            ' <span class="king-tag">最多日数</span>'
            if week_start and len(r.days) == max_days and max_days >= 2
            else ""
        )
        dots = ""
        if week_start:
            dot_spans = []
            for offset in range(7):
                d = week_start + timedelta(days=offset)
                cls = "dot on" if d in r.days else "dot"
                if d == today:
                    cls += " today"
                dot_spans.append(f'<span class="{cls}">{"月火水木金土日"[offset]}</span>')
            dots = f'<div class="dots">{"".join(dot_spans)}</div>'
        rows.append(
            f'<div class="period-row"><div class="period-head"><span class="medal">{medal}</span>'
            f'<span class="period-name">{esc(r.key)}</span>'
            f'<span class="period-hours">{fmt_duration(r.total_h)}{king}</span></div>'
            f'<div class="xp-bar period-bar"><div class="xp-fill" style="width:{width:.1f}%;background:{colors[r.key]}"></div></div>'
            f'{dots}</div>'
        )
    return "".join(rows)


def heatmap_html(user_dates_hours: dict, today: date):
    """直近12週の参戦ヒートマップ（月曜始まり）。"""
    this_monday = today - timedelta(days=today.weekday())
    start = this_monday - timedelta(weeks=11)
    cells = []
    for week in range(12):
        for dow in range(7):
            d = start + timedelta(weeks=week, days=dow)
            hours = user_dates_hours.get(d, 0)
            if d > today:
                level = "future"
            elif hours + EPS >= 2:
                level = "h3"
            elif hours + EPS >= 1:
                level = "h2"
            elif hours > 0:
                level = "h1"
            else:
                level = "h0"
            if d > today:
                cells.append('<span class="heat-cell future" aria-hidden="true"></span>')
            else:
                label = f"{d.isoformat()} {fmt_duration(hours) if hours else '記録なし'}"
                cells.append(
                    f'<span class="heat-cell {level}" role="img" title="{label}" aria-label="{label}"></span>'
                )
    return f'<div class="heatmap">{"".join(cells)}</div>'


CSS = """
<style>
.stApp { background: #0a0e1a; color: #f5f7fc;
  font-family: -apple-system, BlinkMacSystemFont, "Hiragino Sans", "Yu Gothic UI", Meiryo, sans-serif; }
.stApp [data-testid="stMarkdownContainer"] .arena-title { font-size: 24px; font-weight: 800; letter-spacing: .04em; color: #ffd45a;
  margin: 0 0 2px 0; overflow-wrap: anywhere; }
.arena-title::after { content: ""; display: block; width: 72px; height: 3px; margin-top: 6px;
  background: linear-gradient(90deg, #89632a, #ffd45a, #89632a); }
.stApp .stButton button { min-height: 44px; font-weight: 600; background: #121d31;
  color: #f5f7fc; border: 1px solid #526b89; }
.stApp .stButton button:hover, .stApp .stButton button:focus-visible {
  background: #1c304d; border-color: #38bdf8; color: #f5f7fc; }
.stApp .stButton button [data-testid="stMarkdownContainer"] { color: inherit; }
header[data-testid="stHeader"] { background: #0a0e1a; }
header[data-testid="stHeader"], header[data-testid="stHeader"] button,
header[data-testid="stHeader"] svg { color: #f5f7fc; fill: currentColor; }
.stApp [data-baseweb="tab"] [data-testid="stMarkdownContainer"] { color: inherit; }
/* 今日の液晶帯（金ベゼルはここだけ） */
.lcd-wrap { margin: 12px 0; padding: 1px; background: #89632a;
  clip-path: polygon(8px 0, calc(100% - 8px) 0, 100% 8px, 100% calc(100% - 8px),
    calc(100% - 8px) 100%, 8px 100%, 0 calc(100% - 8px), 0 8px); }
.lcd { position: relative; background: #121d31; padding: 14px 16px; min-width: 0;
  overflow-wrap: anywhere;
  clip-path: polygon(7px 0, calc(100% - 7px) 0, 100% 7px, 100% calc(100% - 7px),
    calc(100% - 7px) 100%, 7px 100%, 0 calc(100% - 7px), 0 7px); }
.lcd::before { content: ""; position: absolute; top: 0; left: 8px; right: 8px; height: 2px;
  background: linear-gradient(90deg, #89632a, #ffd45a 35%, #fff3c4 50%, #ffd45a 65%, #89632a); }
.lcd-date { font-size: 13px; font-weight: 600; color: #aabbd2; }
.lcd-main { font-size: 17px; font-weight: 600; margin: 4px 0; }
.lcd-total { font-size: 42px; font-weight: 800; color: #ffd45a;
  font-variant-numeric: tabular-nums; line-height: 1.1; }
.lcd-unit { font-size: 18px; font-weight: 600; color: #aabbd2; margin-left: 2px; }
.lcd-empty { font-size: 20px; font-weight: 700; margin: 6px 0; }
.lamps { display: flex; flex-wrap: wrap; gap: 8px 16px; margin: 8px 0 4px 0; }
.lamps-2col { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 8px 12px; }
.lamp-item { display: inline-flex; align-items: center; gap: 6px; font-weight: 600; min-width: 0; flex-wrap: wrap; }
.lamp-name { min-width: 0; overflow-wrap: anywhere; }
.lamp-time { white-space: nowrap; font-variant-numeric: tabular-nums; }
.lamp { width: 12px; height: 12px; border-radius: 50%; flex: none; position: relative;
  border: 2px solid rgba(255,255,255,0.35); box-sizing: border-box; }
.lamp::after { content: ""; position: absolute; top: 1px; left: 1px; width: 4px; height: 4px;
  border-radius: 50%; background: rgba(255,255,255,0.9); }
.panel-note { font-size: 13px; color: #aabbd2; margin-top: 6px; }
/* イベント: S級カットイン / A級静止帯 */
.cutin { position: relative; overflow: hidden; isolation: isolate; min-height: 108px;
  margin: 12px 0; padding: 18px 34px; text-align: center; border-radius: 4px;
  background: #121d31; border-top: 2px solid #ffd45a; border-bottom: 2px solid #ffd45a;
  overflow-wrap: anywhere; box-shadow: 0 0 18px rgba(255,212,90,0.22); }
.cutin-bg { position: absolute; inset: -4px 18px; z-index: -1; transform: skewX(-10deg);
  border-left: 5px solid #89632a; border-right: 5px solid #89632a; pointer-events: none; }
.cutin-rainbow::before { content: ""; position: absolute; inset: 0;
  background: linear-gradient(90deg, #ff756c, #ffd45a, #34d399, #38bdf8, #b5a1d9) top / 100% 4px no-repeat,
    linear-gradient(90deg, #ff756c, #ffd45a, #34d399, #38bdf8, #b5a1d9) bottom / 100% 4px no-repeat;
  opacity: 0; pointer-events: none;
  animation: rainbow-line 1400ms ease-out var(--d, 0ms) both; }
@keyframes rainbow-line { 0% { opacity: 0; } 15% { opacity: 1; } 60% { opacity: 1; } 100% { opacity: 0; } }
.cutin-headline { font-size: clamp(26px, 8vw, 38px); font-weight: 800; color: #ffd45a;
  text-shadow: 0 2px 0 #422500; line-height: 1.25; }
.cutin-sub { font-size: 15px; font-weight: 600; color: #f5f7fc; margin-top: 4px; }
.moku { display: inline-block; }
.cutin-anim { --d: 0ms; animation: cutin-band 180ms ease-out backwards; }
.cutin-delay { --d: 2000ms; }
.cutin-anim .cutin-headline { animation: cutin-land 140ms ease-out calc(var(--d) + 180ms) backwards; }
.cutin-anim .cutin-sub { animation: cutin-land 140ms ease-out calc(var(--d) + 180ms) backwards; }
.cutin-anim .moku-l { animation: moku-l 140ms ease-out calc(var(--d) + 180ms) backwards; }
.cutin-anim .moku-r { animation: moku-r 140ms ease-out calc(var(--d) + 180ms) backwards; }
.cutin-anim::after { content: ""; position: absolute; top: 0; bottom: 0; width: 40%; left: 0;
  background: linear-gradient(105deg, transparent, rgba(255,243,196,0.35), transparent);
  transform: translateX(-140%); animation: cutin-shine 530ms ease-out calc(var(--d) + 320ms) both;
  pointer-events: none; }
@keyframes cutin-band { from { opacity: 0; transform: translateX(-40px); } to { opacity: 1; transform: translateX(0); } }
@keyframes cutin-land { from { opacity: 0; transform: scale(1.18); } to { opacity: 1; transform: scale(1); } }
@keyframes moku-l { from { opacity: 0; transform: translateX(-35vw); } to { opacity: 1; transform: translateX(0); } }
@keyframes moku-r { from { opacity: 0; transform: translateX(35vw); } to { opacity: 1; transform: translateX(0); } }
@keyframes cutin-shine { from { transform: translateX(-140%); } to { transform: translateX(360%); } }
.event-a { border-left: 4px solid #38bdf8; background: #121d31; border-radius: 4px;
  padding: 10px 14px; margin: 10px 0; font-size: 16px; font-weight: 700;
  overflow-wrap: anywhere; }
/* 共同目標（囲わない） */
.team { margin: 14px 0; min-width: 0; }
.team-head { display: flex; align-items: baseline; gap: 12px; flex-wrap: wrap; }
.team-label { font-size: 17px; font-weight: 600; }
.team-total { font-size: 27px; font-weight: 700; font-variant-numeric: tabular-nums; }
.team-bar { margin-top: 6px; }
/* 個人カード */
.fighter-grid { display: grid; grid-template-columns: minmax(0, 1fr); gap: 14px; margin: 12px 0; }
@media (min-width: 900px) { .fighter-grid { grid-template-columns: minmax(0,1fr) minmax(0,1fr); } }
.fighter { position: relative; background: #121d31; border: 1px solid #263851;
  border-radius: 6px; padding: 14px; min-width: 0; overflow-wrap: anywhere; }
.fighter::before { content: ""; position: absolute; top: 0; left: 0; width: 24px; height: 3px;
  background: #526b89; transform: skewX(-35deg); }
.fighter-head { display: flex; align-items: baseline; gap: 8px; flex-wrap: wrap; }
.medal { font-size: 17px; font-weight: 600; }
.rank-1 { color: #ffd45a; }
.fighter-name { font-size: 17px; font-weight: 600; min-width: 0; overflow-wrap: anywhere; }
.fighter-hours { margin-left: auto; font-size: 27px; font-weight: 700;
  font-variant-numeric: tabular-nums; }
.fighter-title { font-size: 15px; font-weight: 600; color: #f5f7fc; margin: 2px 0 6px 0;
  display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
.aura-label { color: #aabbd2; font-size: 13px; font-weight: 400;
  display: inline-flex; align-items: center; gap: 6px; }
.aura-line { display: inline-block; height: 2px; background: #38bdf8; }
.xp-row { display: flex; align-items: baseline; gap: 12px; flex-wrap: wrap; }
.lv { font-size: 21px; font-weight: 800; font-variant-numeric: tabular-nums; }
.today-plus { font-size: 17px; font-weight: 700; color: #ff963d;
  font-variant-numeric: tabular-nums; }
.xp-bar { position: relative; display: flex; height: 12px; border-radius: 2px;
  overflow: visible; background: #263851; margin: 6px 0; }
.xp-fill { height: 100%; background: #38bdf8; }
.xp-today { background: #ff963d; box-sizing: border-box; }
.xp-today { position: relative; }
.xp-today.has-sep::before { content: ""; position: absolute; right: 100%; top: 0; bottom: 0;
  width: 1px; background: #0a0e1a; }
.team-fill { background: #34d399; }
.period-bar .xp-fill { background: #38bdf8; }
.xp-marker { position: absolute; top: -5px; width: 3px; height: 5px; transform: translateX(-50%); }
.marker-normal { background: transparent; }
.marker-green { background: #34d399; }
.marker-red { background: #ff756c; }
.marker-gold { background: #ffd45a; box-shadow: 0 0 10px rgba(255,212,90,0.45); }
.yokoku { font-size: 15px; font-weight: 400; color: #aabbd2;
  font-variant-numeric: tabular-nums; line-height: 1.4; }
.yokoku-green .remain { color: #34d399; font-weight: 600; }
.yokoku-red .remain { color: #ff756c; font-weight: 700; }
.yokoku-red::before { content: ""; display: inline-block; width: 14px; height: 2px;
  background: #ff756c; vertical-align: middle; margin-right: 6px; }
.yokoku-gold .remain { color: #ffd45a; }
.yokoku-gold .remain { font-size: 20px; font-weight: 800;
  text-shadow: 0 0 10px rgba(255,212,90,0.45); }
.title-hot { font-weight: 700; }
.fighter-sub { display: flex; flex-wrap: wrap; gap: 4px 14px; font-size: 13px;
  color: #aabbd2; margin-top: 4px; }
.next-title.hot { color: #ffd45a; font-weight: 700; }
.streak { font-weight: 600; color: #f5f7fc; }
/* 期間ランキング */
.period-empty { color: #aabbd2; padding: 12px 0; font-weight: 600; }
.period-row { border-top: 1px solid #263851; padding: 10px 0; min-width: 0;
  overflow-wrap: anywhere; }
.period-head { display: flex; align-items: baseline; gap: 8px; flex-wrap: wrap; }
.period-name { font-size: 17px; font-weight: 600; min-width: 0; overflow-wrap: anywhere; }
.period-hours { margin-left: auto; font-size: 17px; font-weight: 700;
  font-variant-numeric: tabular-nums; }
.king-tag { font-size: 12px; font-weight: 700; color: #aabbd2;
  border: 1px solid #526b89; border-radius: 3px; padding: 1px 6px; }
.period-bar { height: 10px; }
.dots { display: flex; gap: 6px; margin-top: 8px; }
.dot { flex: 1; text-align: center; padding: 4px 0; border-radius: 4px; font-size: 13px;
  border: 1px solid #263851; color: #aabbd2; min-width: 0; }
.dot.on { background: rgba(56,189,248,0.22); border-color: #38bdf8; color: #f5f7fc;
  font-weight: 700; }
.dot.today { border: 1px solid #f5f7fc; outline: 1px solid #f5f7fc; outline-offset: 2px; }
/* バッジ・ヒートマップ・指標 */
.badge-chips { display: flex; flex-wrap: wrap; gap: 8px; margin: 8px 0; }
.badge-chip { border: 1px solid #263851; color: #aabbd2; border-radius: 4px;
  padding: 3px 8px; font-size: 13px; font-weight: 600; background: #121d31; }
.heatmap { display: grid; grid-template-rows: repeat(7, 14px); grid-auto-flow: column;
  grid-auto-columns: minmax(0, 1fr); gap: 3px; padding: 6px 0; max-width: 320px; }
.heat-cell { height: 14px; border-radius: 3px; background: rgba(255,255,255,0.08); }
.heat-cell.h1 { background: rgba(56,189,248,0.35); }
.heat-cell.h2 { background: rgba(56,189,248,0.65); }
.heat-cell.h3 { background: #38bdf8; }
.heat-cell.future { background: transparent; }
.heat-legend { display: flex; align-items: center; gap: 6px; flex-wrap: wrap;
  font-size: 12px; color: #aabbd2; margin-top: 2px; }
.heat-legend .heat-cell { width: 12px; height: 12px; flex: none; }
.stApp h1, .stApp h2, .stApp h3, [data-testid="stMetricLabel"] { color: #f5f7fc; }
.stApp h2 { font-size: 17px; font-weight: 600; margin: 18px 0 8px 0; }
.stApp h3 { font-size: 16px; font-weight: 600; margin: 14px 0 6px 0; }
.stApp [data-testid="stMarkdownContainer"], .stApp label { color: #f5f7fc; }
.stApp [data-testid="stMarkdownContainer"] h2,
.stApp [data-testid="stMarkdownContainer"] h3 { padding: 0; }
.stApp [data-testid="stCaptionContainer"] { color: #aabbd2; opacity: 1; }
.stApp [data-baseweb="tab"] { color: #aabbd2; }
.stApp [data-baseweb="tab"][aria-selected="true"] { color: #f5f7fc; }
.stApp [data-testid="stExpander"] { background: #121d31; border: 1px solid #263851;
  border-radius: 6px; }
.stApp [data-testid="stExpander"] summary {
  background: #121d31; color: #f5f7fc; }
.stApp [data-testid="stExpander"] summary:hover,
.stApp [data-testid="stExpander"] summary:focus-visible { background: #1c304d; }
.stApp [data-testid="stExpander"] summary svg { color: #f5f7fc; fill: #f5f7fc; }
div[data-testid="stMetric"] { background: transparent; border: none; padding: 4px 0; }
div[data-testid="stMetricValue"] { font-size: 26px; font-weight: 700; color: #f5f7fc;
  font-variant-numeric: tabular-nums; }
@media (max-width: 430px) {
  .lcd { padding: 10px 12px; }
  .cutin { margin: 6px 0; padding: 12px 36px; }
  .team { margin: 8px 0; }
}
@media (prefers-reduced-motion: reduce) {
  .stApp *, .stApp *::before, .stApp *::after {
    animation: none !important; transition: none !important; scroll-behavior: auto !important; }
  .cutin-anim::after, .cutin-rainbow::before { display: none !important; }
  .stBalloons, [data-testid="stBalloons"] { display: none !important; }
}
</style>
"""


def main():
    load_dotenv()
    token = os.environ["DISCORD_TOKEN"]
    channel_id = int(os.environ["DISCORD_CHANNEL_ID"])
    today = datetime.now(ZoneInfo("Asia/Tokyo")).date()

    st.set_page_config(page_title="もくもくアリーナ", layout="wide")
    st.markdown(CSS, unsafe_allow_html=True)
    st.markdown('<p class="arena-title">もくもくアリーナ</p>', unsafe_allow_html=True)

    if st.button("記録を更新"):
        with get_db_session() as sess:
            asyncio.run(init_history(sess, token, channel_id))
            st.cache_data.clear()
            st.rerun()

    with get_db_session() as sess:
        data = get_all_histories(sess)

    intervals = aggregate_time_intervals(data)
    df = pd.DataFrame(intervals)
    if not df.empty:
        df = df[df["date"] <= today].reset_index(drop=True)

    if df.empty:
        st.markdown(
            today_panel_html(today, df, [], {}), unsafe_allow_html=True
        )
        st.markdown(team_goal_html(0.0), unsafe_allow_html=True)
        st.markdown("## 今週・今月の順位")
        st.markdown(period_rows_html(pd.DataFrame(), {}), unsafe_allow_html=True)
        return

    balloon_slot = st.empty()
    balloons_now = False
    if not st.session_state.get("celebrated"):
        with balloon_slot:
            st.balloons()
        st.session_state["celebrated"] = True
        balloons_now = True

    # ユーザー固定色（初参戦順）
    first_seen = df.groupby("key")["start"].min().sort_values()
    order = list(first_seen.index)
    colors = {u: USER_COLORS[i % len(USER_COLORS)] for i, u in enumerate(order)}

    # ---------- ランキング ----------
    ranking = (
        df.groupby("key")
        .agg(
            total_h=("duration_hours", "sum"),
            count=("duration_hours", "count"),
            last_date=("date", "max"),
        )
        .reset_index()
        .sort_values("total_h", ascending=False)
        .reset_index(drop=True)
    )
    ranks = min_ranks(dict(zip(ranking["key"], ranking["total_h"])))
    ranking["rank"] = [ranks[k] for k in ranking["key"]]
    today_per_user = df[df["date"] == today].groupby("key")["duration_hours"].sum()
    ranking["today_h"] = [float(today_per_user.get(u, 0.0)) for u in ranking["key"]]
    today_max = df[df["date"] == today].groupby("key")["duration_hours"].max()
    ranking["today_max"] = [float(today_max.get(u, 0.0)) for u in ranking["key"]]
    ranking["streak"] = [
        current_streak(set(df[df["key"] == u]["date"]), today) for u in ranking["key"]
    ]
    week_ago = today - timedelta(days=6)
    ranking["days7"] = [
        df[(df["key"] == u) & (df["date"] >= week_ago) & (df["date"] <= today)]["date"].nunique()
        for u in ranking["key"]
    ]
    ranking["title"] = [title_for(t) for t in ranking["total_h"]]

    # ---------- 今日の戦況 ----------
    today_df = df[df["date"] == today]
    st.markdown(today_panel_html(today, today_df, order, colors), unsafe_allow_html=True)

    # ---------- イベント祝福 ----------
    banner_slot = st.empty()
    events = detect_events(df, today)
    if events:
        shown = st.session_state.setdefault("shown_event_ids", set())
        new_s = [e for e in events if e["grade"] == "S" and e["id"] not in shown]
        animate_id = new_s[0]["id"] if new_s else None
        banner_slot.markdown(
            events_html(events, animate_id=animate_id, delay=balloons_now),
            unsafe_allow_html=True,
        )
        shown.update(e["id"] for e in new_s)

    # ---------- 共同目標 ----------
    st.markdown(team_goal_html(float(df["duration_hours"].sum())), unsafe_allow_html=True)

    # ---------- ファイターカード ----------
    st.markdown("## みんなの記録")
    st.markdown(fighter_cards_html(ranking, colors), unsafe_allow_html=True)

    # ---------- 週間・月間 ----------
    st.markdown("## 今週・今月の順位")
    week_start = today - timedelta(days=today.weekday())
    month_start = today.replace(day=1)
    tab_week, tab_month = st.tabs(["今週", "今月"])
    with tab_week:
        weekly = period_ranking(df, week_start, today)
        st.markdown(
            period_rows_html(weekly, colors, week_start=week_start, today=today),
            unsafe_allow_html=True,
        )
    with tab_month:
        monthly = period_ranking(df, month_start, today)
        st.markdown(period_rows_html(monthly, colors, empty_label="今月の記録はこれから"), unsafe_allow_html=True)

    # ---------- 全体サマリー ----------
    st.markdown("## 全体の記録")
    c1, c2, c3 = st.columns(3)
    c1.metric("総参戦回数", f"{len(df)} 回")
    week_total = df[(df["date"] >= week_start) & (df["date"] <= today)]["duration_hours"].sum()
    c2.metric("今週のチーム合計", fmt_duration(week_total))
    best_day = df.groupby("date")["duration_hours"].sum().max()
    c3.metric("1日の最大合計", fmt_duration(best_day))

    # 日毎の集計
    daily_stats = df.groupby("date")["duration_hours"].sum().reset_index()
    daily_stats.columns = ["日付", "稼働時間"]
    fig_bar = px.bar(
        daily_stats,
        x="日付",
        y="稼働時間",
        title="日毎の稼働時間",
        color_discrete_sequence=["#00e5ff"],
    )
    fig_bar.update_traces(width=86400000 * 3, marker_line_width=0)
    fig_bar.update_layout(bargap=0)
    st.plotly_chart(neon_fig(fig_bar, "#00e5ff"), use_container_width=True)

    # ---------- ユーザー別 ----------
    user_list = list(ranking["key"])
    user_tabs = st.tabs([md_escape(u) for u in user_list])
    for tab, user_name in zip(user_tabs, user_list):
        with tab:
            r = ranking[ranking["key"] == user_name].iloc[0]
            st.markdown(
                f"<h3>{esc(user_name)} さん {esc(r['title'].split(' ', 1)[-1])}</h3>",
                unsafe_allow_html=True,
            )
            user_df = df[df["key"] == user_name].sort_values("start", ascending=False)
            total_h = user_df["duration_hours"].sum()
            avg_h = user_df["duration_hours"].mean()
            count = len(user_df)

            col1, col2, col3, col4 = st.columns(4)
            col1.metric("総稼働時間", fmt_duration(total_h))
            col2.metric("平均稼働時間", fmt_duration(avg_h))
            col3.metric("もくもく回数", f"{count} 回")
            col4.metric("連続参戦", f"🔥 {int(r['streak'])} 日連続" if r["streak"] > 0 else "-")

            badges = badges_for(
                total_h, count, int(r["streak"]), user_df["date"].nunique(), int(r["days7"])
            )
            if badges:
                chips = "".join(
                    f'<span class="badge-chip">{esc(b)}</span>' for b in badges
                )
                st.markdown(f'<div class="badge-chips">{chips}</div>', unsafe_allow_html=True)

            last7 = user_df[
                (user_df["date"] >= today - timedelta(days=6))
                & (user_df["date"] <= today)
            ]["duration_hours"].sum()
            prev7 = user_df[
                (user_df["date"] >= today - timedelta(days=13))
                & (user_df["date"] <= today - timedelta(days=7))
            ]["duration_hours"].sum()
            compare = (
                f"（前の7日より +{fmt_duration(last7 - prev7)}）"
                if last7 > prev7 + EPS
                else ""
            )
            st.markdown(f"### 直近7日 {fmt_duration(last7)}{compare}")

            st.markdown("### この12週間")
            st.caption("左が11週前・上が月曜。明るいほど長く参戦した日です。")
            daily_hours = user_df.groupby("date")["duration_hours"].sum().to_dict()
            st.markdown(heatmap_html(daily_hours, today), unsafe_allow_html=True)
            st.markdown(
                '<div class="heat-legend">'
                '<span class="heat-cell h0"></span>記録なし'
                '<span class="heat-cell h1"></span>1時間未満'
                '<span class="heat-cell h2"></span>1〜2時間未満'
                '<span class="heat-cell h3"></span>2時間以上</div>',
                unsafe_allow_html=True,
            )

            st.write("### 推移グラフ")
            view_mode = st.radio(
                f"表示単位 ({md_escape(user_name)})",
                ["日別", "月別"],
                horizontal=True,
                key=f"radio_{user_name}",
            )
            if view_mode == "日別":
                user_daily = user_df.groupby("date")["duration_hours"].sum().reset_index()
                fig_daily = px.area(
                    user_daily,
                    x="date",
                    y="duration_hours",
                    title=f"{esc(user_name)} さんの稼働推移",
                    labels={"duration_hours": "時間(h)", "date": "日付"},
                    color_discrete_sequence=["#00e5ff"],
                )
                fig_daily.update_traces(mode="lines+markers")
                st.plotly_chart(neon_fig(fig_daily), use_container_width=True)
            else:
                user_monthly = (
                    user_df.groupby("month")["duration_hours"]
                    .agg(["sum", "mean", "count"])
                    .reset_index()
                )
                user_monthly.columns = ["month", "total_h", "avg_h", "count"]
                m_tab1, m_tab2, m_tab3 = st.tabs(["合計時間", "平均時間", "回数"])
                with m_tab1:
                    fig_monthly_sum = px.bar(
                        user_monthly,
                        x="month",
                        y="total_h",
                        text_auto=True,
                        title=f"{esc(user_name)} さんの月別合計稼働時間",
                        labels={"total_h": "合計時間(h)", "month": "年月"},
                        color_discrete_sequence=["#38bdf8"],
                    )
                    fig_monthly_sum.update_xaxes(type="category")
                    st.plotly_chart(
                        neon_fig(fig_monthly_sum, "#38bdf8"), use_container_width=True
                    )
                with m_tab2:
                    fig_monthly_avg = px.line(
                        user_monthly,
                        x="month",
                        y="avg_h",
                        markers=True,
                        text=[f"{v:.2f}h" for v in user_monthly["avg_h"]],
                        title=f"{esc(user_name)} さんの月別平均稼働時間",
                        labels={"avg_h": "平均時間(h)", "month": "年月"},
                        color_discrete_sequence=["#34d399"],
                    )
                    fig_monthly_avg.update_traces(textposition="top center")
                    fig_monthly_avg.update_xaxes(type="category")
                    st.plotly_chart(neon_fig(fig_monthly_avg), use_container_width=True)
                with m_tab3:
                    fig_monthly_cnt = px.bar(
                        user_monthly,
                        x="month",
                        y="count",
                        text_auto=True,
                        title=f"{esc(user_name)} さんの月別稼働回数",
                        labels={"count": "回数", "month": "年月"},
                        color_discrete_sequence=["#ff963d"],
                    )
                    fig_monthly_cnt.update_xaxes(type="category")
                    st.plotly_chart(
                        neon_fig(fig_monthly_cnt, "#ff963d"), use_container_width=True
                    )

    if st.checkbox("稼働タイムラインを表示"):
        st.dataframe(df)


if __name__ == "__main__":
    main()
