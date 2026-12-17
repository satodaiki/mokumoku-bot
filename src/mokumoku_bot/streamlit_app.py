import asyncio
import math
import os
import random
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
USER_COLORS = ["#ff2e88", "#2eff6a", "#00e5ff", "#ff9d00", "#c77dff", "#ff5252"]
EPS = 1e-9  # 浮動小数点誤差の許容値
AURA_NAMES = ["通常", "点火", "燃焼", "覚醒", "超覚醒MAX"]
MEDALS = {1: "🥇", 2: "🥈", 3: "🥉"}


def aggregate_time_intervals(
    data: List[History],
):
    """datetime型のデータから稼働時間を集計"""
    last_start_dict = {}
    intervals = []

    # DBから順序不定で返るため、開始/終了のペアリング前に必ず時刻順に並べる
    for d in sorted(data, key=lambda x: x.created_at):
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
    """1h未満は分表示（最低1分）。"""
    if hours <= 0:
        return "0分"
    if hours < 1:
        minutes = max(1, round(hours * 60))
        return "1時間" if minutes >= 60 else f"{minutes}分"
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
                "text": "🌈 全員集合！アリーナ完全覚醒！",
            }
        )

    for user in today_users:
        if user in long_users:
            continue  # 8h超セッションを含むユーザーの個人イベントは抑制
        total_now = totals_now[user]
        candidates = []
        if user not in totals_before:
            candidates.append(
                (6, "A", f"new:{user}:{today.isoformat()}", "🌱 新戦士参戦！")
            )
        else:
            total_before = totals_before[user]
            if title_for(total_now) != title_for(total_before):
                candidates.append(
                    (
                        1,
                        "S",
                        f"title:{user}:{title_for(total_now)}",
                        f"👑 称号昇格！「{title_for(total_now)}」",
                    )
                )
            if ranks_now[user] < ranks_before[user]:
                candidates.append(
                    (
                        2,
                        "S",
                        f"rank:{user}:{ranks_now[user]}:{today.isoformat()}",
                        f"⚔️ {ranks_now[user]}位に浮上！",
                    )
                )
            if level_of(total_now) > level_of(total_before):
                candidates.append(
                    (
                        3,
                        "A",
                        f"lv:{user}:{level_of(total_now)}",
                        f"⚡ LEVEL UP! Lv.{level_of(total_now)}",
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
                            "🏆 1日の自己ベスト更新！NEW RECORD!",
                        )
                    )
            last_date = user_before["date"].max()
            if last_date <= today - timedelta(days=COMEBACK_DAYS + 1):
                candidates.append(
                    (5, "A", f"back:{user}:{today.isoformat()}", "🎉 おかえりなさい！")
                )
        if candidates:
            priority, grade, event_id, text = min(candidates)
            events.append(
                {
                    "id": event_id,
                    "grade": grade,
                    "priority": priority,
                    "name": user,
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
        badges.append("⚡ 連続参戦の化身")
    if count >= 30:
        badges.append("🎯 常連ハンター")
    for threshold in (100, 300, 500):
        if total_h + EPS >= threshold:
            badges.append(f"🏅 累積{threshold}時間")
    if distinct_days >= 100:
        badges.append("📅 参戦100日")
    if days7 >= 5:
        badges.append("🌅 直近7日で5日参戦")
    return badges


def neon_fig(fig, bar_color=None):
    if bar_color:
        fig.update_traces(marker_color=bar_color)
    fig.update_layout(
        template="plotly_dark",
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="rgba(0,0,0,0)",
        font=dict(color="#ffffff", size=14),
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
            f'<div class="arena-panel awake-0"><div class="tag-row"><span class="stamp-tag">速報</span></div>'
            f'<div class="panel-title">📅 {date_label} 本日の稼働速報</div>'
            f'<div class="panel-main">🌌 今日の記録はこれから ― 最初の1回で点火しよう</div>'
            f'<div class="panel-note">本日開始・完了済みの記録を表示しています</div></div>'
        )
    per_user = today_df.groupby("key")["duration_hours"].sum().to_dict()
    chips = "".join(
        f'<span class="chip" style="border-color:{colors[u]}">{esc(u)} {fmt_duration(per_user[u])}</span>'
        for u in order
        if u in per_user
    )
    n = len(per_user)
    stage = 1 if n == 1 else (2 if n == 2 else 3)
    stage_name = {1: "点火", 2: "燃焼", 3: "覚醒"}[stage]
    flames = "🔥" * n
    total = today_df["duration_hours"].sum()
    last_end = today_df["end"].max()
    return (
        f'<div class="arena-panel awake-{stage}"><div class="tag-row"><span class="diag-tag">{n}人参戦</span></div>'
        f'<div class="panel-title">📅 {date_label} 本日の稼働速報</div>'
        f'<div class="panel-main"><span class="plate">{flames} {n}人が参戦 ― アリーナ{stage_name}！ 合計 {fmt_duration(total)}</span></div>'
        f'<div class="chips">{chips}</div>'
        f'<div class="panel-note">本日開始・完了済みの記録 / 最終終了 {last_end.strftime("%H:%M")}</div></div>'
    )


def events_html(events):
    if not events:
        return ""
    banners = []
    for e in events:
        name_part = f"{esc(e['name'])}さん " if e["name"] else ""
        cls = "event-s" if e["grade"] == "S" else "event-a"
        badge = "🎰 大当たり級" if e["grade"] == "S" else "🔥 激熱演出"
        banners.append(
            f'<div class="event-banner {cls}"><span class="event-badge">{badge}</span> '
            f'{name_part}{esc(e["text"])}</div>'
        )
    return "".join(banners)


def rain_html(delay_s: float):
    emojis = ["🎉", "⭐", "🔥", "💎", "👑", "⚡"]
    spans = "".join(
        f'<span style="left:{i * 4 + (i % 3)}%;animation-delay:{delay_s + (i % 8) * 0.09:.2f}s">{emojis[i % len(emojis)]}</span>'
        for i in range(24)
    )
    return f'<div class="emoji-rain" aria-hidden="true">{spans}</div>'


def team_goal_html(team_total: float):
    adjusted = team_total + EPS
    next_step = (math.floor(adjusted / TEAM_STEP_H) + 1) * TEAM_STEP_H
    prev_step = next_step - TEAM_STEP_H
    progress = min(99.0, (adjusted - prev_step) / TEAM_STEP_H * 100)
    big_goal = (math.floor(adjusted / TEAM_BIG_STEP_H) + 1) * TEAM_BIG_STEP_H
    if big_goal <= next_step:
        big_goal += TEAM_BIG_STEP_H
    return (
        f'<div class="arena-panel team-panel"><div class="tag-row"><span class="stamp-tag">BONUS</span>'
        f'<span class="diag-tag">次の節目 {int(next_step)}時間</span></div>'
        f'<div class="panel-title">🎰 共同目標BONUS ― みんなの積み上げ</div>'
        f'<div class="panel-main"><span class="plate">累計 {fmt_total_h(team_total)}時間 / 次の節目 {int(next_step)}時間まであと{fmt_remaining(next_step - team_total)}</span></div>'
        f'<div class="xp-bar"><div class="xp-fill team-fill" style="width:{progress:.1f}%"></div></div>'
        f'<div class="panel-note">🏆 大目標 {int(big_goal)}時間まであと{fmt_remaining(big_goal - team_total)}</div></div>'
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
        nt_name, nt_remain = next_title(total)
        nt_cls = "next-title hot" if nt_remain <= TITLE_EMPHASIS_H + EPS else "next-title"
        rival_part = ""
        above = [t for t in totals if t > total + EPS]
        if above:
            gap = min(above) - total
            if gap <= RIVAL_MAX_GAP + EPS:
                rival_part = f'<span class="rival">⚔️ 上の順位まであと{fmt_remaining(gap)}</span>'
        medal = MEDALS.get(r.rank, f"{r.rank}位")
        stage = aura_stage(r.days7)
        first_cls = " fighter-first" if r.rank == 1 else ""
        if r.streak > 0 and r.today_h > 0:
            streak_part = f'<span class="streak">🔥連チャン中 {int(r.streak)}日連続</span>'
        elif r.streak > 0:
            streak_part = f'<span class="streak">🔥連続参戦 {int(r.streak)}日継続中</span>'
        else:
            streak_part = ""
        lvup_part = (
            '<span class="lvup">🎰 本日LEVEL UP!</span>'
            if (
                r.today_h > 0
                and r.today_max <= LONG_SESSION_H
                and level_of(total) > level_of(total - r.today_h)
            )
            else ""
        )
        total_label = fmt_duration(total) if total < 1 else f"{fmt_total_h(total)}時間"
        crown = "👑" if r.rank == 1 else ""
        streak_stamp = '<span class="stamp-tag">連チャン中</span>' if r.streak > 0 and r.today_h > 0 else ""
        cards.append(
            f'<div class="fighter aura-{stage}{first_cls}" style="--user-color:{colors[r.key]}">'
            f'<div class="fx-clip" aria-hidden="true"><div class="fx"></div></div>'
            f'<div class="tag-row"><span class="diag-tag">{medal}{crown}</span>{streak_stamp}</div>'
            f'<div class="fighter-head"><span class="medal">{medal}</span>'
            f'<span class="fighter-name" style="color:{colors[r.key]}">{esc(r.key)}</span>'
            f'<span class="fighter-hours">{total_label}</span></div>'
            f'<div class="fighter-title">{esc(r.title)} <span class="aura-label">オーラ:{AURA_NAMES[stage]}</span></div>'
            f'<div class="xp-row"><span class="lv">Lv.{lv}</span>'
            f'<div class="xp-bar"><div class="xp-fill" style="width:{min(99.0, base_seg / LV_H * 100):.1f}%"></div>'
            f'<div class="xp-fill xp-today" style="width:{today_seg / LV_H * 100:.1f}%"></div></div>'
            f'<span class="xp-remain">次Lvまであと{fmt_remaining(next_lv_remain)}</span></div>'
            f'<div class="fighter-sub"><span class="{nt_cls}">次は{esc(nt_name)}まであと{fmt_remaining(nt_remain)}</span>'
            f'{rival_part}{streak_part}{lvup_part}</div></div>'
        )
    return f'<div class="fighter-grid">{"".join(cards)}</div>'


def period_rows_html(period, colors, week_start=None, today=None):
    if period.empty:
        return '<div class="arena-panel awake-0"><div class="panel-main">🎺 号砲待ち ― 全員横一線、最初の1回で首位だ！</div></div>'
    max_h = period["total_h"].max()
    max_days = max(len(d) for d in period["days"]) if week_start else 0
    rows = []
    for r in period.itertuples():
        medal = MEDALS.get(r.rank, f"{r.rank}位")
        width = r.total_h / max_h * 100 if max_h > 0 else 0
        king = " 👑日数王" if week_start and len(r.days) == max_days and max_days >= 2 else ""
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
        king_tag = '<div class="tag-row"><span class="diag-tag">👑日数王</span></div>' if king else ""
        rows.append(
            f'<div class="period-row">{king_tag}<div class="period-head"><span class="medal">{medal}</span>'
            f'<span class="period-name">{esc(r.key)}</span>'
            f'<span class="period-hours">{fmt_duration(r.total_h)}{king}</span></div>'
            f'<div class="xp-bar"><div class="xp-fill season-fill" style="width:{width:.1f}%;box-shadow:inset 0 0 0 2px {colors[r.key]},0 0 14px rgba(255,210,31,0.8)"></div></div>'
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
            elif hours >= 2:
                level = "h3"
            elif hours >= 1:
                level = "h2"
            elif hours > 0:
                level = "h1"
            else:
                level = "h0"
            cells.append(
                f'<span class="heat-cell {level}" title="{d.isoformat()} {fmt_duration(hours) if hours else "記録なし"}"></span>'
            )
    return f'<div class="heatmap">{"".join(cells)}</div>'



def build_labels(df, today):
    """テロップ/札/パネル共通の表示文字列を1回だけ作る純関数（実データのみ）。"""
    weekday = "月火水木金土日"[today.weekday()]
    date_label = f"{today.month}月{today.day}日({weekday})"
    labels = {"date_label": date_label, "a": [], "b": [], "c": []}
    if df.empty:
        labels["a"] = [f"{date_label} 今日の記録はこれから ― 最初の1回で点火しよう",
                       "朝活で大当たりを狙え！"]
        labels["b"] = ["🎰 出陣ファイター", "朝活で大当たりを狙え！"]
        labels["c"] = ["🎺 号砲待ち ― 全員横一線、最初の1回で首位だ！"]
        return labels
    today_df = df[df["date"] == today]
    if today_df.empty:
        labels["a"].append(f"{date_label} 今日の記録はこれから ― 最初の1回で点火しよう")
    else:
        n = today_df["key"].nunique()
        labels["a"].append(f"{date_label} {n}人が参戦 合計{fmt_duration(today_df['duration_hours'].sum())}")
    totals = df.groupby("key")["duration_hours"].sum().to_dict()
    ranks = min_ranks(totals)
    leaders = [u for u, r in ranks.items() if r == 1]
    pairs = []
    for u in leaders:
        t = totals[u]
        pairs.append(f"{u} {fmt_duration(t) if t < 1 else fmt_total_h(t) + '時間'}")
    labels["a"].append("🥇 " + "・".join(pairs))
    labels["a"].append("朝活で大当たりを狙え！")
    labels["b"] = ["🎰 出陣ファイター", "⚔️ ライバル対決", "🔥 オーラ全開を狙え！",
                   "👑 称号を狙え", "朝活で大当たりを狙え！"]
    week_start = today - timedelta(days=today.weekday())
    month_start = today.replace(day=1)
    for name, start in (("今週", week_start), ("今月", month_start)):
        period = period_ranking(df, start, today)
        if period.empty:
            labels["c"].append(f"{name}は号砲待ち")
        else:
            tops = period[period["rank"] == 1]
            pairs = [f"{r.key} {fmt_duration(float(r.total_h))}" for r in tops.itertuples()]
            labels["c"].append(f"{name}首位 " + "・".join(pairs))
    week_total = df[(df["date"] >= week_start) & (df["date"] <= today)]["duration_hours"].sum()
    week_label = fmt_duration(week_total) if 0 < week_total < 1 else f"{fmt_total_h(week_total)}時間"
    labels["week_total_label"] = week_label
    labels["c"].append(f"今週のチーム合計 {week_label}")
    return labels


def ticker_html(items, cls="ticker-red"):
    """流れるテロップ帯（装飾。読み上げ対象外、値はlabels由来のみ）。"""
    seq = "".join(f'<span class="ticker-item">★ {esc(i)}</span>' for i in items)
    est_px = sum(len(i) * 17 + 60 for i in items) or 400
    reps = max(1, math.ceil(1500 / est_px))
    half = seq * reps
    speed = 75.0 if cls == "ticker-gold" else 50.0
    dur = max(10.0, est_px * reps / speed)
    return (f'<div class="ticker {cls}" aria-hidden="true">'
            f'<div class="ticker-track" style="--dur:{dur:.1f}s">'
            f'<div class="ticker-half">{half}</div><div class="ticker-half">{half}</div>'
            f'</div></div>')


def band_html(cls="band-flame"):
    return f'<div class="band {cls}" aria-hidden="true"></div>'


def section(key):
    """セクション背景コンテナ（gap=None固定、間隔はCSS）。"""
    try:
        return st.container(key=f"sec-{key}", gap=None)
    except TypeError:
        return st.container()

CSS = """
<style>
/* ===== 紹介LP密度: 暗赤紫地×金×宝石レール×テロップ×札（演出のみ） ===== */
:root { --gold:#ffd21f; --gold2:#ff9d00; --red:#e60012; --pink:#ff2e88;
  --cyan:#00e5ff; --green:#2eff6a; --ink:#fff7e6; --sub:#f3c9d4; }
.stApp { color: var(--ink); font-weight: 700; font-variant-numeric: tabular-nums;
  background:
    radial-gradient(ellipse 70% 34% at 50% 0%, rgba(255,210,31,0.34), transparent 70%),
    radial-gradient(circle at 8% 22%, rgba(255,46,136,0.30) 0, transparent 42%),
    radial-gradient(circle at 94% 55%, rgba(0,229,255,0.22) 0, transparent 46%),
    radial-gradient(circle, rgba(255,210,31,0.30) 0 1.6px, transparent 2.4px),
    radial-gradient(circle, rgba(255,247,230,0.20) 0 1px, transparent 1.8px),
    repeating-linear-gradient(45deg, rgba(255,210,31,0.07) 0 8px, transparent 8px 20px),
    linear-gradient(180deg, #2a0010 0%, #140008 48%, #1c0008 100%);
  background-size: auto, auto, auto, 23px 23px, 37px 43px, auto, auto;
  background-attachment: fixed; }
/* 左右固定宝石レール（モバイルでも縮小維持・操作部に重ねない） */
.stApp::before, .stApp::after { content:""; position: fixed; top: 60px; bottom: 0;
  width: 14px; z-index: 40; pointer-events: none;
  background:
    radial-gradient(circle at 50% 9px, var(--cyan) 0 4px, #fff 4.6px 5.4px, transparent 6.4px),
    radial-gradient(circle at 50% 9px, var(--pink) 0 4px, #fff 4.6px 5.4px, transparent 6.4px),
    radial-gradient(circle at 50% 9px, var(--gold) 0 4px, #fff 4.6px 5.4px, transparent 6.4px),
    radial-gradient(circle at 50% 9px, var(--green) 0 4px, #fff 4.6px 5.4px, transparent 6.4px),
    linear-gradient(90deg, #7a4a00, var(--gold), #fff3b0, var(--gold2), #7a4a00);
  background-size: 14px 72px, 14px 72px, 14px 72px, 14px 72px, 100% 100%;
  background-position: 0 0, 0 18px, 0 36px, 0 54px, 0 0;
  background-repeat: repeat-y, repeat-y, repeat-y, repeat-y, no-repeat;
  box-shadow: 0 0 14px rgba(255,210,31,0.85); height: calc(100% + 72px);
  animation: rail-chase 1.8s steps(4) infinite; }
.stApp::before { left: 0; } .stApp::after { right: 0; }
@keyframes rail-chase { to { transform: translateY(-72px); } }
.block-container { padding: 72px 24px 40px !important; max-width: 1280px; }
/* ヘッダー（ボタンに枠・発光なし） */
[data-testid="stHeader"] { background: linear-gradient(180deg, #3a0016, #1c0008) !important;
  border-bottom: 3px solid var(--gold); box-shadow: 0 2px 14px rgba(255,210,31,0.55); }
[data-testid="stHeader"] button, [data-testid="stHeader"] a {
  border: none !important; box-shadow: none !important;
  background: transparent !important; color: var(--gold) !important; }
/* 標準部品の文字色（ライトテーマ端末対策） */
[data-testid="stWidgetLabel"], [data-testid="stWidgetLabel"] p,
[data-testid="stRadio"] label, [data-testid="stRadio"] p,
[data-testid="stCaptionContainer"], [data-testid="stCaptionContainer"] p,
[data-testid="stExpander"] summary, [data-testid="stExpander"] summary p,
.stApp p, .stApp li { color: var(--ink); font-weight: 700; }
[data-testid="stCaptionContainer"] p { color: var(--sub); }
/* セクション地（色相違い＋多層柄） */
[class*="st-key-sec-"] { position: relative; border-radius: 18px;
  padding: 14px 12px 18px; margin: 0; row-gap: 8px !important; overflow: visible; }
[class*="st-key-sec-"]::before { content:""; position:absolute; inset:0; border-radius:18px;
  pointer-events:none; z-index:0;
  background:
    radial-gradient(ellipse 80% 46% at 50% 0%, var(--sec-glow, rgba(255,46,136,0.30)), transparent 72%),
    radial-gradient(ellipse 60% 40% at 50% 105%, var(--sec-glow, rgba(255,46,136,0.22)), transparent 72%),
    repeating-conic-gradient(from 0deg at 50% -25%, rgba(255,210,31,0.10) 0deg 7deg, transparent 7deg 15deg),
    radial-gradient(circle at 6px 8px, rgba(255,210,31,0.55) 0 3px, transparent 4px),
    radial-gradient(circle at calc(100% - 6px) 8px, rgba(255,46,136,0.55) 0 3px, transparent 4px),
    radial-gradient(circle, rgba(255,210,31,0.38) 0 1.6px, transparent 2.4px),
    radial-gradient(circle, rgba(255,247,230,0.22) 0 1px, transparent 1.8px),
    repeating-linear-gradient(45deg, rgba(255,210,31,0.08) 0 9px, transparent 9px 22px),
    linear-gradient(180deg, var(--sec-a,#2a0010), var(--sec-b,#140008));
  background-size: auto, auto, auto, 12px 16px, 100% 16px, 17px 23px, 37px 43px, auto, auto;
  background-position: 0 0, 0 0, 0 0, left top, right top, 0 0, 0 0, 0 0, 0 0;
  background-repeat: no-repeat, no-repeat, no-repeat, repeat-y, repeat-y, repeat, repeat, repeat, no-repeat; }
[class*="st-key-sec-"] > * { position: relative; z-index: 1; }
.st-key-sec-hero { --sec-a:#3d0018; --sec-b:#1c0008; --sec-glow:rgba(255,210,31,0.42);
  overflow: hidden; text-align: center; }
.st-key-sec-hero::after { content:""; position:absolute; inset:-55%; z-index:0; pointer-events:none;
  background: repeating-conic-gradient(from 0deg at 50% 42%,
    rgba(255,210,31,0.15) 0deg 7deg, transparent 7deg 15deg);
  animation: hero-rays 46s linear infinite; }
@keyframes hero-rays { to { transform: rotate(360deg); } }
.st-key-sec-today { --sec-a:#33000f; --sec-b:#180008; --sec-glow:rgba(230,0,18,0.36); }
.st-key-sec-team { --sec-a:#0d2a10; --sec-b:#04140a; --sec-glow:rgba(46,255,106,0.30); }
.st-key-sec-fighter { --sec-a:#2a0033; --sec-b:#14001c; --sec-glow:rgba(255,46,136,0.34); }
.st-key-sec-season { --sec-a:#33200a; --sec-b:#1a0d00; --sec-glow:rgba(255,157,0,0.34); }
.st-key-sec-status { --sec-a:#00222e; --sec-b:#000d14; --sec-glow:rgba(0,229,255,0.30); }
.st-key-sec-user { --sec-a:#2e0a2e; --sec-b:#160014; --sec-glow:rgba(199,125,255,0.32); }
.st-key-sec-timeline { --sec-a:#241a05; --sec-b:#120c00; --sec-glow:rgba(255,210,31,0.28); }
/* テロップ帯 */
.ticker { overflow: hidden; height: 34px; margin: 2px 0; border-top: 3px solid var(--gold);
  border-bottom: 3px solid var(--gold); box-shadow: 0 0 16px rgba(255,210,31,0.65);
  display:flex; align-items:center; }
.ticker-red { background: linear-gradient(180deg,#ff5a3c,var(--red) 55%,#8f000c); }
.ticker-gold { background: linear-gradient(180deg,#fff3b0,var(--gold) 55%,var(--gold2)); }
.ticker-rainbow { background: linear-gradient(90deg,#ff2e88,#ff9d00,#ffd21f,#2eff6a,#00e5ff,#c77dff); }
.ticker-track { display:flex; width:max-content; animation: ticker-move var(--dur,18s) linear infinite; }
.ticker-half { display:flex; white-space:nowrap; }
.ticker-item { font-weight:900; font-size:1rem; letter-spacing:0.12em; padding:0 18px;
  color:#fff7e6; text-shadow:1.5px 0 0 #140008,-1.5px 0 0 #140008,0 1.5px 0 #140008,0 -1.5px 0 #140008; }
.ticker-gold .ticker-item { color:#4a1000; text-shadow:none; }
@keyframes ticker-move { to { transform: translateX(-50%); } }
/* 炎帯・宝石炎金帯・締め金帯 */
.band { height: 20px; margin: 2px 0; }
.band-flame { background:
  radial-gradient(circle at 10px 100%, #fff3b0 0 4px, var(--gold) 5px 8px, var(--gold2) 9px 12px, transparent 13px),
  radial-gradient(circle at 10px 100%, #fff 0 3px, #ff5a3c 4px 7px, var(--red) 8px 11px, transparent 12px),
  linear-gradient(180deg,#5a2d00,#2a1200);
  background-size: 28px 20px, 28px 20px, 100% 100%;
  background-position: 0 0, 14px 0, 0 0; background-repeat: repeat-x, repeat-x, no-repeat;
  box-shadow: 0 0 14px rgba(255,157,0,0.8); }
.band-gem { height: 24px; background:
  radial-gradient(circle at 12px 50%, var(--cyan) 0 5px, #fff 5.6px 6.4px, transparent 7.4px),
  radial-gradient(circle at 12px 50%, var(--pink) 0 5px, #fff 5.6px 6.4px, transparent 7.4px),
  radial-gradient(circle at 12px 50%, var(--green) 0 5px, #fff 5.6px 6.4px, transparent 7.4px),
  radial-gradient(circle at 10px 100%, #fff3b0 0 4px, var(--gold2) 5px 9px, transparent 10px),
  linear-gradient(90deg,#8a5a00,var(--gold),#fff3b0,var(--gold),#8a5a00);
  background-size: 72px 24px, 72px 24px, 72px 24px, 28px 24px, 100% 100%;
  background-position: 0 0, 24px 0, 48px 0, 0 0, 0 0;
  background-repeat: repeat-x, repeat-x, repeat-x, repeat-x, no-repeat;
  box-shadow: 0 0 16px rgba(255,210,31,0.85); }
.band-close { height: 26px; background:
  radial-gradient(circle at 13px 50%, var(--pink) 0 5px, #fff 5.6px 6.4px, transparent 7.4px),
  radial-gradient(circle at 13px 50%, var(--cyan) 0 5px, #fff 5.6px 6.4px, transparent 7.4px),
  linear-gradient(90deg,#8a5a00,var(--gold),#fff3b0,var(--gold),#8a5a00);
  background-size: 52px 26px, 52px 26px, 100% 100%;
  background-position: 0 0, 26px 0, 0 0; background-repeat: repeat-x, repeat-x, no-repeat;
  border-radius: 999px; box-shadow: 0 0 18px rgba(255,210,31,0.9); }
.gem-strip { height: 18px; margin: 6px 0; border-radius: 999px;
  background:
    radial-gradient(circle at 9px 50%, var(--pink) 0 5px, var(--gold) 6px 8px, transparent 9px),
    radial-gradient(circle at 9px 50%, var(--cyan) 0 5px, var(--gold) 6px 8px, transparent 9px),
    linear-gradient(90deg, #8a5a00, var(--gold), #fff3b0, var(--gold), #8a5a00);
  background-size: 54px 18px, 54px 18px, 100% 100%;
  background-position: 0 0, 27px 0, 0 0; background-repeat: repeat-x, repeat-x, no-repeat;
  box-shadow: 0 0 16px rgba(255,210,31,0.8), inset 0 2px 3px rgba(255,255,255,0.8); }
/* ヒーロー */
.stApp .arena-title { font-size: clamp(2.6rem, 13.5vw, 5rem); font-weight: 900; text-align: center;
  letter-spacing: 0.04em; line-height: 1.12; margin: 6px 0 2px; overflow-wrap: anywhere;
  background: linear-gradient(180deg,#fff9c4 0%,#ffd21f 22%,#ff9d00 42%,#ff2e88 64%,#c77dff 84%,#00e5ff 100%);
  -webkit-background-clip: text; background-clip: text; -webkit-text-fill-color: transparent;
  filter: drop-shadow(0 2px 0 #7a2d00) drop-shadow(0 4px 0 #4a1000)
          drop-shadow(0 7px 0 rgba(0,0,0,0.6)) drop-shadow(0 0 20px rgba(255,46,136,0.8)); }
.stApp .arena-title span { white-space:nowrap; }
@media (max-width:600px){ .stApp .arena-title .title-line { display:block; } }
.stApp .arena-sub { display:inline-block; text-align:center; font-size: clamp(1rem,4.6vw,1.35rem);
  font-weight:900; letter-spacing:0.14em; color:#ffd21f; margin:4px 0 8px; padding:6px 18px;
  background: repeating-linear-gradient(45deg, rgba(255,210,31,0.12) 0 8px, transparent 8px 16px),
    rgba(10,0,6,0.82);
  border:3px solid var(--gold); outline:2px solid #fff3b0; outline-offset:-8px; border-radius:14px;
  box-shadow:0 0 20px rgba(255,210,31,0.7); overflow-wrap:anywhere; }
.hero-bursts { display:flex; justify-content:space-between; gap:6px; margin:2px 0; }
.burst { display:inline-flex; align-items:center; justify-content:center; text-align:center;
  width:64px; height:64px; flex:0 0 auto; font-weight:900; font-size:0.92rem; line-height:1.15;
  color:#4a1000; padding:6px;
  background: radial-gradient(circle, #fff9c4 0 34%, var(--gold) 55%, var(--gold2) 78%, var(--red) 100%);
  clip-path: polygon(50% 0,60% 12%,76% 4%,78% 20%,94% 16%,90% 33%,100% 44%,90% 55%,98% 70%,84% 74%,86% 90%,70% 86%,62% 100%,50% 89%,37% 100%,30% 86%,14% 91%,16% 75%,2% 70%,10% 56%,0 44%,11% 33%,6% 17%,22% 20%,25% 5%,39% 12%);
  filter: drop-shadow(0 0 10px rgba(255,210,31,0.9)); }
.burst-pink { background: radial-gradient(circle,#fff 0 30%,#ffb3d1 52%,var(--pink) 78%,#8f0040 100%); color:#fff;
  text-shadow:1.5px 0 0 #140008,-1.5px 0 0 #140008,0 1.5px 0 #140008,0 -1.5px 0 #140008; }
.burst-cyan { background: radial-gradient(circle,#fff 0 30%,#b3f4ff 52%,var(--cyan) 78%,#005a6e 100%); color:#00303c; }
.rot-l { transform: rotate(-9deg); } .rot-r { transform: rotate(9deg); }
.chip-row { display:flex; flex-wrap:wrap; gap:8px; justify-content:center; margin:8px 0 2px; }
.feat-chip { border:2px solid #fff; border-radius:999px; padding:3px 14px; font-weight:900;
  color:#fff; text-shadow:1.5px 0 0 #140008,-1.5px 0 0 #140008,0 1.5px 0 #140008,0 -1.5px 0 #140008;
  box-shadow:0 3px 0 rgba(0,0,0,0.65), 0 0 12px rgba(255,255,255,0.35); }
.feat-chip:nth-child(4n+1){background:var(--pink);transform:rotate(-1.5deg);}
.feat-chip:nth-child(4n+2){background:#00a8c8;transform:rotate(1.5deg);}
.feat-chip:nth-child(4n+3){background:#c77a00;transform:rotate(-1.5deg);}
.feat-chip:nth-child(4n+4){background:#0a9e3e;transform:rotate(1.5deg);}
/* 更新ボタン（限定セレクタ・ピル立体・光層のみ点滅） */
.st-key-refresh button { position:relative; overflow:hidden; width:100%; min-height:52px;
  border:3px solid #fff3b0 !important; border-radius:999px !important;
  background: linear-gradient(180deg,#fff3b0,var(--gold) 48%,var(--gold2)) !important;
  color:#4a1000 !important; font-weight:900 !important; letter-spacing:0.12em;
  box-shadow:0 5px 0 #7a2d00, 0 0 22px rgba(255,210,31,0.85) !important; }
.st-key-refresh button p { color:#4a1000 !important; font-weight:900; }
.st-key-refresh button::after { content:""; position:absolute; inset:0; pointer-events:none;
  background: linear-gradient(115deg, transparent 30%, rgba(255,255,255,0.75) 50%, transparent 70%);
  transform: translateX(-120%); animation: btn-gloss 2.6s ease-in-out infinite; }
.st-key-refresh button:active { transform:translateY(4px); box-shadow:0 1px 0 #7a2d00,0 0 22px rgba(255,210,31,0.85) !important; }
@keyframes btn-gloss { 0%,55%{transform:translateX(-120%);} 85%,100%{transform:translateX(120%);} }
/* パネル・カード（金二重枠＋四隅宝石＋柄） */
.arena-panel, .fighter, .period-row { border-radius:16px; border:3px solid transparent;
  background:
    radial-gradient(circle at 13px 13px, var(--pink) 0 4px, #fff 4.6px 5.4px, transparent 6.4px),
    radial-gradient(circle at calc(100% - 13px) 13px, var(--cyan) 0 4px, #fff 4.6px 5.4px, transparent 6.4px),
    radial-gradient(circle at 13px calc(100% - 13px), var(--green) 0 4px, #fff 4.6px 5.4px, transparent 6.4px),
    radial-gradient(circle at calc(100% - 13px) calc(100% - 13px), var(--gold) 0 4px, #fff 4.6px 5.4px, transparent 6.4px),
    radial-gradient(circle, rgba(255,210,31,0.30) 0 1.6px, transparent 2.4px),
    repeating-linear-gradient(45deg, rgba(255,210,31,0.08) 0 9px, transparent 9px 22px),
    linear-gradient(160deg, rgba(42,0,16,0.97), rgba(16,0,8,0.98)) padding-box,
    linear-gradient(135deg,#fff3b0,var(--gold) 30%,var(--gold2) 55%,var(--gold) 80%,#fff3b0) border-box;
  background-size:auto,auto,auto,auto,23px 23px,auto,auto,auto;
  box-shadow:0 0 22px rgba(255,210,31,0.5), inset 0 0 0 2px rgba(255,243,176,0.75),
    inset 0 0 26px rgba(255,46,136,0.28);
  min-width:0; overflow-wrap:anywhere; position:relative; }
.arena-panel { padding:16px; margin:10px 0; }
.awake-1{box-shadow:0 0 26px rgba(255,157,0,0.85),inset 0 0 0 2px rgba(255,243,176,0.75),inset 0 0 24px rgba(255,157,0,0.3);}
.awake-2{box-shadow:0 0 32px rgba(255,46,136,0.9),inset 0 0 0 2px rgba(255,243,176,0.75),inset 0 0 26px rgba(255,46,136,0.35);}
.awake-3{box-shadow:0 0 42px rgba(0,229,255,0.95),0 0 70px rgba(255,210,31,0.5),inset 0 0 0 2px rgba(255,243,176,0.8),inset 0 0 28px rgba(0,229,255,0.35);}
.team-panel{box-shadow:0 0 30px rgba(46,255,106,0.65),0 0 50px rgba(255,210,31,0.4),inset 0 0 0 2px rgba(255,243,176,0.75),inset 0 0 24px rgba(46,255,106,0.25);}
.plate { display:inline-block; padding:2px 10px; border-radius:8px;
  background: repeating-linear-gradient(45deg, rgba(255,210,31,0.10) 0 7px, transparent 7px 14px),
    rgba(8,0,6,0.86);
  border-top:1px solid var(--gold); border-bottom:1px solid var(--gold); }
.panel-title { font-size:1.2rem; font-weight:900; letter-spacing:0.14em; color:#fff;
  text-shadow:0 2px 0 #5a0030,0 0 12px rgba(255,46,136,0.85); }
.panel-main { font-size:clamp(1.3rem,5.5vw,1.7rem); font-weight:900; margin:6px 0; color:#ffd21f;
  text-shadow:1.5px 0 0 #140008,-1.5px 0 0 #140008,0 1.5px 0 #140008,0 -1.5px 0 #140008,
    0 0 16px rgba(255,210,31,0.8); }
.panel-note { display:inline-block; font-size:0.88rem; font-weight:700; color:var(--sub);
  background:rgba(0,0,0,0.72); border-radius:999px; padding:2px 12px; margin-top:6px; }
.chips { display:flex; flex-wrap:wrap; gap:8px; margin:8px 0; }
.chip { border:2px solid #fff; border-radius:999px; padding:4px 12px; font-weight:900; color:#fff;
  background:linear-gradient(180deg,rgba(90,0,48,0.95),rgba(10,0,6,0.92));
  box-shadow:0 3px 0 rgba(0,0,0,0.65),0 0 12px rgba(255,210,31,0.55); overflow-wrap:anywhere; }
.chip:nth-child(odd){transform:rotate(-1.2deg);} .chip:nth-child(even){transform:rotate(1.2deg);}
/* イベント帯 */
.event-banner { border-radius:14px; padding:16px 14px; margin:10px 0; text-align:center;
  font-size:clamp(1.25rem,5.5vw,1.6rem); font-weight:900; overflow-wrap:anywhere;
  position:relative; overflow:hidden; border:3px solid var(--gold); }
.event-s { color:#1c0008;
  background:
    radial-gradient(circle at 14px 14px,#fff 0 4px,var(--gold) 5px 8px,transparent 9px),
    repeating-conic-gradient(from 0deg at 50% 50%,rgba(255,255,255,0.32) 0deg 8deg,transparent 8deg 16deg),
    linear-gradient(90deg,#ff2e88,#ff9d00,#ffd21f,#2eff6a,#00e5ff,#ff2e88);
  background-size:44px 28px,100% 100%,220% 100%;
  box-shadow:0 0 38px rgba(255,210,31,0.95),0 0 70px rgba(255,46,136,0.7); }
.event-a { color:#fff;
  background:
    radial-gradient(circle at 14px 14px,#ffd21f 0 4px,#ff9d00 5px 8px,transparent 9px),
    linear-gradient(rgba(0,0,0,0.38),rgba(0,0,0,0.38)),
    linear-gradient(90deg,#8f000c,var(--red),var(--pink),var(--gold2));
  background-size:44px 28px,100% 100%,100% 100%;
  text-shadow:0 2px 0 rgba(0,0,0,0.6); box-shadow:0 0 28px rgba(255,46,136,0.9); }
.event-badge { display:inline-block; padding:2px 14px; margin:2px 4px; border-radius:999px;
  background:linear-gradient(180deg,#fff9c4,var(--gold) 55%,var(--gold2)); color:#4a1000;
  border:2px solid #fff; box-shadow:0 0 16px rgba(255,210,31,0.95); transform:rotate(-2deg); }
.emoji-rain { position:fixed; inset:0; pointer-events:none; z-index:9999; overflow:hidden; }
.emoji-rain span { position:absolute; top:-8vh; font-size:2rem; opacity:0;
  animation:rain-fall 1.8s ease-in 1 forwards; }
@keyframes rain-fall { 0%{transform:translateY(0) rotate(0);opacity:1;}
  100%{transform:translateY(115vh) rotate(300deg);opacity:0.9;} }
/* ファイター */
.fighter-grid { display:grid; grid-template-columns:1fr; gap:26px; margin:26px 0 12px; }
@media (min-width:900px){ .fighter-grid{grid-template-columns:1fr 1fr;} }
.fighter { padding:20px 16px 16px; isolation:isolate; }
.fighter::before { content:""; position:absolute; top:0; left:10px; right:10px; height:6px;
  border-radius:0 0 8px 8px; background:linear-gradient(180deg,#fff,var(--user-color,#ff2e88) 55%,transparent);
  box-shadow:0 0 12px var(--user-color,#ff2e88); z-index:2; pointer-events:none; }
.fx-clip { position:absolute; inset:0; border-radius:inherit; overflow:hidden; z-index:-1; pointer-events:none; }
.aura-4 .fx { position:absolute; inset:-60%; pointer-events:none;
  background:conic-gradient(from 0deg,transparent,rgba(46,255,106,0.4),transparent,rgba(255,46,136,0.4),transparent,rgba(255,210,31,0.4),transparent);
  animation:aura-spin 5s linear 2; }
@keyframes aura-spin { to { transform:rotate(360deg); } }
.fighter:nth-child(odd){transform:rotate(-0.7deg);} .fighter:nth-child(even){transform:rotate(0.7deg);}
.fighter-first { background:
    radial-gradient(circle at 13px 13px,var(--pink) 0 4px,#fff 4.6px 5.4px,transparent 6.4px),
    radial-gradient(circle at calc(100% - 13px) 13px,var(--cyan) 0 4px,#fff 4.6px 5.4px,transparent 6.4px),
    radial-gradient(circle at 13px calc(100% - 13px),var(--green) 0 4px,#fff 4.6px 5.4px,transparent 6.4px),
    radial-gradient(circle at calc(100% - 13px) calc(100% - 13px),var(--gold) 0 4px,#fff 4.6px 5.4px,transparent 6.4px),
    repeating-conic-gradient(from 0deg at 50% -30%,rgba(255,210,31,0.20) 0deg 7deg,transparent 7deg 15deg),
    radial-gradient(circle,rgba(255,210,31,0.32) 0 1.6px,transparent 2.4px),
    linear-gradient(160deg,rgba(58,32,0,0.97),rgba(28,10,0,0.98)) padding-box,
    linear-gradient(135deg,#fff,var(--gold) 25%,var(--gold2) 50%,var(--gold) 75%,#fff3b0) border-box;
  background-size:auto,auto,auto,auto,auto,23px 23px,auto,auto;
  box-shadow:0 0 42px rgba(255,210,31,0.95),0 0 84px rgba(255,157,0,0.55),
    inset 0 0 0 2px rgba(255,255,255,0.85), inset 0 0 30px rgba(255,210,31,0.3); }
.aura-1{box-shadow:0 0 20px rgba(255,157,0,0.75),inset 0 0 0 2px rgba(255,243,176,0.7),inset 0 0 20px rgba(255,157,0,0.25);}
.aura-2{box-shadow:0 0 28px rgba(255,46,136,0.9),inset 0 0 0 2px rgba(255,243,176,0.7),inset 0 0 22px rgba(255,46,136,0.3);}
.aura-3{box-shadow:0 0 36px rgba(0,229,255,0.95),inset 0 0 0 2px rgba(255,243,176,0.7),inset 0 0 24px rgba(0,229,255,0.3);}
.aura-4{box-shadow:0 0 44px rgba(46,255,106,0.95),0 0 80px rgba(255,210,31,0.5),inset 0 0 0 2px rgba(255,243,176,0.8);}
.fighter.fighter-first{box-shadow:0 0 42px rgba(255,210,31,0.95),0 0 84px rgba(255,157,0,0.55),inset 0 0 0 2px rgba(255,255,255,0.85),inset 0 0 30px rgba(255,210,31,0.3);}
.tag-row { position:absolute; top:-14px; left:14px; right:14px; display:flex; flex-wrap:wrap; gap:8px; z-index:3; pointer-events:none; }
.diag-tag { display:inline-block; padding:2px 12px; font-weight:900; font-size:0.9rem; color:#fff;
  background:linear-gradient(180deg,#ff5a3c,var(--red)); border:2px solid #fff; border-radius:6px;
  transform:rotate(-6deg); box-shadow:0 3px 0 rgba(0,0,0,0.65),0 0 12px rgba(230,0,18,0.8);
  text-shadow:1.5px 0 0 #140008,-1.5px 0 0 #140008,0 1.5px 0 #140008,0 -1.5px 0 #140008; }
.stamp-tag { display:inline-block; padding:2px 12px; font-weight:900; font-size:0.9rem; color:#4a1000;
  background:linear-gradient(180deg,#fff9c4,var(--gold) 60%,var(--gold2)); border:2px dashed #7a2d00;
  border-radius:6px; transform:rotate(4deg); box-shadow:0 3px 0 rgba(0,0,0,0.65),0 0 12px rgba(255,210,31,0.85); }
.fighter-head { display:flex; padding:4px 10px; border-radius:8px; background:repeating-linear-gradient(45deg,rgba(255,210,31,0.10) 0 7px,transparent 7px 14px),rgba(8,0,6,0.86); border-top:1px solid var(--gold); border-bottom:1px solid var(--gold); align-items:baseline; gap:8px; flex-wrap:wrap; }
.medal { font-size:2rem; filter:drop-shadow(0 0 8px rgba(255,210,31,0.9)); }
.fighter-name { font-size:1.5rem; font-weight:900; min-width:0; overflow-wrap:anywhere;
  text-shadow:1.5px 0 0 #140008,-1.5px 0 0 #140008,0 1.5px 0 #140008,0 -1.5px 0 #140008; }
.fighter-hours { margin-left:auto; font-size:clamp(1.7rem,7vw,2.3rem); font-weight:900;
  background:linear-gradient(180deg,#fff9c4,#ffd21f 40%,#ff9d00 75%,var(--gold));
  -webkit-background-clip:text; background-clip:text; -webkit-text-fill-color:transparent;
  filter:drop-shadow(0 2px 0 #7a2d00) drop-shadow(0 0 12px rgba(255,210,31,0.8)); }
.fighter-title { font-size:1.1rem; color:#ffd21f; font-weight:900; margin:4px 0; letter-spacing:0.06em;
  text-shadow:1.5px 0 0 #140008,-1.5px 0 0 #140008,0 1.5px 0 #140008,0 -1.5px 0 #140008; }
.aura-label { color:var(--sub); font-size:0.92rem; }
.xp-row { display:flex; align-items:center; gap:8px; margin:8px 0; flex-wrap:wrap; }
.lvup { color:var(--green); font-weight:900; text-shadow:0 0 10px rgba(46,255,106,0.9); }
.lv { font-weight:900; color:var(--green); white-space:nowrap; text-shadow:0 0 10px rgba(46,255,106,0.8); }
.xp-bar { flex:1; min-width:120px; display:flex; height:20px; border-radius:999px; overflow:hidden;
  background:repeating-linear-gradient(45deg,rgba(255,255,255,0.10) 0 7px,transparent 7px 14px),rgba(0,0,0,0.7);
  border:2px solid rgba(255,210,31,0.85); box-shadow:inset 0 2px 4px rgba(0,0,0,0.8),0 0 12px rgba(255,210,31,0.5); }
.xp-fill { height:100%;
  background:linear-gradient(180deg,rgba(255,255,255,0.85),transparent 45%),
    repeating-linear-gradient(45deg,rgba(255,255,255,0.28) 0 7px,transparent 7px 14px),
    linear-gradient(90deg,var(--cyan),var(--green),#ffd21f);
  box-shadow:0 0 14px rgba(0,229,255,0.9); }
.xp-today { background:linear-gradient(180deg,rgba(255,255,255,0.9),transparent 45%),
    repeating-linear-gradient(45deg,rgba(255,255,255,0.3) 0 7px,transparent 7px 14px),
    linear-gradient(90deg,#ffd21f,#ff9d00,var(--pink)); }
.team-fill { background:linear-gradient(180deg,rgba(255,255,255,0.85),transparent 45%),
    repeating-linear-gradient(45deg,rgba(255,255,255,0.28) 0 7px,transparent 7px 14px),
    linear-gradient(90deg,var(--green),#ffd21f,#ff9d00); }
.season-fill { background:linear-gradient(180deg,rgba(255,255,255,0.85),transparent 45%),
    repeating-linear-gradient(45deg,rgba(255,255,255,0.24) 0 7px,transparent 7px 14px),
    linear-gradient(90deg,#c77a00,var(--gold),#fff3b0); }
.xp-remain { font-size:0.92rem; font-weight:900; white-space:nowrap; color:#fff; }
.fighter-sub { display:flex; flex-wrap:wrap; gap:6px 14px; font-size:0.97rem; color:#fff; font-weight:700;
  text-shadow:1.5px 0 0 #140008,-1.5px 0 0 #140008,0 1.5px 0 #140008,0 -1.5px 0 #140008; }
.next-title.hot { color:#ffd21f; font-weight:900; }
.rival { color:#ff8a80; font-weight:900; }
.streak { font-weight:900; color:#ffcc80; }
/* シーズン行 */
.period-row { padding:16px 14px 12px; margin:22px 0 10px; }
.period-head { display:flex; padding:4px 10px; border-radius:8px; background:repeating-linear-gradient(45deg,rgba(255,210,31,0.10) 0 7px,transparent 7px 14px),rgba(8,0,6,0.86); border-top:1px solid var(--gold); border-bottom:1px solid var(--gold); align-items:baseline; gap:8px; flex-wrap:wrap; margin-bottom:8px; }
.period-name { font-size:1.25rem; font-weight:900; min-width:0; overflow-wrap:anywhere; color:#fff;
  text-shadow:1.5px 0 0 #140008,-1.5px 0 0 #140008,0 1.5px 0 #140008,0 -1.5px 0 #140008; }
.period-hours { margin-left:auto; font-size:clamp(1.3rem,5.5vw,1.7rem); font-weight:900; color:var(--gold);
  text-shadow:0 2px 0 #7a2d00,0 0 14px rgba(255,210,31,0.85); }
.dots { display:flex; gap:6px; margin-top:8px; }
.dot { flex:1; text-align:center; padding:4px 0; border-radius:999px; font-size:0.85rem; font-weight:700;
  border:1px solid rgba(255,210,31,0.55); color:#d8c8cc; background:rgba(0,0,0,0.6); }
.dot.on { color:#fff; font-weight:900; border-color:var(--gold);
  background:radial-gradient(circle at 50% 35%,#fff9c4,#ff9d00 55%,#bf360c);
  box-shadow:0 0 14px rgba(255,157,0,0.95); text-shadow:0 1px 2px rgba(0,0,0,0.7); }
.dot.today { border:2px solid #fff; }
.badge-chips { display:flex; flex-wrap:wrap; gap:10px; margin:10px 0; }
.badge-chip { border:2px dashed #7a2d00; color:#4a1000; border-radius:6px; padding:4px 12px;
  font-weight:900; background:linear-gradient(180deg,#fff9c4,var(--gold) 60%,var(--gold2));
  box-shadow:0 3px 0 rgba(0,0,0,0.65),0 0 14px rgba(255,210,31,0.75); }
.badge-chip:nth-child(odd){transform:rotate(-2deg);} .badge-chip:nth-child(even){transform:rotate(2deg);}
.heatmap { display:grid; grid-template-rows:repeat(7,1fr); grid-auto-flow:column;
  grid-auto-columns:1fr; gap:3px; width:100%; padding:8px; border-radius:12px;
  background:repeating-linear-gradient(45deg,rgba(255,210,31,0.08) 0 8px,transparent 8px 16px),rgba(8,0,6,0.8);
  border:2px solid rgba(255,210,31,0.7); }
.heat-cell { width:100%; aspect-ratio:1; border-radius:3px; background:rgba(255,255,255,0.14); }
.heat-cell.h1 { background:rgba(255,157,0,0.65); }
.heat-cell.h2 { background:#ff9d00; box-shadow:0 0 7px rgba(255,157,0,0.85); }
.heat-cell.h3 { background:linear-gradient(180deg,#fff9c4,var(--gold)); box-shadow:0 0 10px rgba(255,210,31,0.95); }
.heat-cell.future { background:transparent; }
/* 見出しプラーク（★★★付き） */
.stApp h2 { font-weight:900; letter-spacing:0.18em; color:#fff; text-align:center;
  padding:10px 12px; margin:8px 0; border-radius:14px;
  background:repeating-linear-gradient(45deg,rgba(255,210,31,0.12) 0 8px,transparent 8px 16px),rgba(10,0,6,0.85);
  border:3px solid var(--gold); outline:2px solid #fff3b0; outline-offset:-8px;
  box-shadow:0 0 20px rgba(255,210,31,0.65);
  text-shadow:0 2px 0 #5a0030,0 0 14px rgba(255,46,136,0.7); }
.stApp h2::before, .stApp h2::after { content:"★★★"; color:var(--gold); letter-spacing:0.1em;
  margin:0 10px; text-shadow:0 0 12px rgba(255,210,31,0.95); }
.stApp h3 { font-weight:900; letter-spacing:0.1em; color:#ffd21f;
  text-shadow:1.5px 0 0 #140008,-1.5px 0 0 #140008,0 1.5px 0 #140008,0 -1.5px 0 #140008,
    0 0 12px rgba(255,210,31,0.6); }
.cheer-plaque { font-size:clamp(1.05rem,4.6vw,1.3rem); font-weight:900; letter-spacing:0.1em;
  color:#fff; text-align:center; padding:10px 14px; margin:10px 0 18px; border-radius:14px;
  background:repeating-linear-gradient(45deg,rgba(0,229,255,0.12) 0 8px,transparent 8px 16px),rgba(10,0,6,0.85);
  border:3px solid var(--pink); outline:2px solid var(--cyan); outline-offset:-8px;
  box-shadow:0 0 18px rgba(255,46,136,0.7);
  text-shadow:1.5px 0 0 #140008,-1.5px 0 0 #140008,0 1.5px 0 #140008,0 -1.5px 0 #140008; }
/* metricプラーク四隅宝石 */
div[data-testid="stMetric"] { border-radius:14px; padding:12px; border:3px solid transparent;
  background:
    radial-gradient(circle at 11px 11px,var(--pink) 0 3.6px,#fff 4.2px 5px,transparent 6px),
    radial-gradient(circle at calc(100% - 11px) 11px,var(--cyan) 0 3.6px,#fff 4.2px 5px,transparent 6px),
    radial-gradient(circle at 11px calc(100% - 11px),var(--green) 0 3.6px,#fff 4.2px 5px,transparent 6px),
    radial-gradient(circle at calc(100% - 11px) calc(100% - 11px),var(--gold) 0 3.6px,#fff 4.2px 5px,transparent 6px),
    repeating-linear-gradient(45deg,rgba(255,210,31,0.09) 0 8px,transparent 8px 16px),
    linear-gradient(160deg,rgba(42,0,16,0.97),rgba(16,0,8,0.98)) padding-box,
    linear-gradient(135deg,#fff3b0,var(--gold),var(--gold2),var(--gold)) border-box;
  box-shadow:0 0 20px rgba(255,210,31,0.55), inset 0 0 0 2px rgba(255,243,176,0.7); }
[data-testid="stMetricLabel"], [data-testid="stMetricLabel"] p { color:var(--sub) !important;
  font-weight:900; letter-spacing:0.1em; }
div[data-testid="stMetricValue"] { font-size:clamp(1.8rem,7vw,2.4rem); font-weight:900; color:var(--gold);
  text-shadow:0 2px 0 #7a2d00,0 0 16px rgba(255,210,31,0.85); }
/* タブ・ツールバー保護（四辺枠/輪shadow/金黄下線なし・暗色ストライプ地＋ピンク下線のみ） */
[data-baseweb="tab-list"] { background:repeating-linear-gradient(45deg,rgba(255,255,255,0.06) 0 8px,transparent 8px 16px),
    rgba(10,0,6,0.88) !important;
  border:none !important; box-shadow:none !important; border-radius:10px; }
[data-baseweb="tab"] { border:none !important; box-shadow:none !important;
  background:transparent !important; }
[data-baseweb="tab"] p { font-weight:900; letter-spacing:0.12em; color:var(--ink); }
[data-baseweb="tab"][aria-selected="false"] p { color:var(--sub); opacity:0.75; }
[data-baseweb="tab-highlight"] { background:var(--pink) !important; height:4px !important; }
[data-baseweb="tab-border"] { background:rgba(255,255,255,0.22) !important; }
[data-testid="stExpander"] { background:repeating-linear-gradient(45deg,rgba(255,255,255,0.05) 0 8px,transparent 8px 16px),
    rgba(10,0,6,0.88); border:none; border-radius:12px; }
[data-testid="stExpander"] summary { background:repeating-linear-gradient(45deg,rgba(255,46,136,0.14) 0 8px,transparent 8px 16px),
    rgba(20,0,12,0.9); border-radius:10px; }
[data-testid="stExpander"] summary { font-weight:900; letter-spacing:0.12em; }
@media (max-width:600px){
  .stApp{ background-attachment:scroll; }
  .stApp::before,.stApp::after{ width:10px; }
  .block-container{ padding:68px 16px 36px !important; }
  .ticker{ height:30px; } .ticker-item{ font-size:0.9rem; }
  .band-flame{ height:17px; } .band-gem{ height:20px; }
  .burst{ width:54px; height:54px; font-size:0.8rem; }
  div[data-testid="stMetric"]{ padding:8px; }
  div[data-testid="stMetricValue"]{ font-size:1.6rem; }
  .stApp h2{ letter-spacing:0.08em; font-size:1.25rem; }
  .stApp h2::before,.stApp h2::after{ margin:0 4px; }
}
@media (max-width:380px){
  .stApp::before,.stApp::after{ width:8px; background-size:8px 72px,8px 72px,8px 72px,8px 72px,100% 100%; }
  .ticker{ height:26px; } .burst{ width:46px; height:46px; font-size:0.72rem; }
  .block-container{ padding:66px 13px 34px !important; }
}
@media (prefers-reduced-motion: reduce){
  .stApp::before,.stApp::after,.st-key-sec-hero::after,.ticker-track,.aura-4 .fx,
  .st-key-refresh button::after,.emoji-rain span{ animation:none !important; transition:none !important; }
  .ticker-track{ transform:none; }
  .ticker-half:last-child{ display:none; }
  .emoji-rain,.stBalloons{ display:none !important; }
}
</style>
"""


def main():
    load_dotenv()
    token = os.environ["DISCORD_TOKEN"]
    channel_id = int(os.environ["DISCORD_CHANNEL_ID"])
    today = datetime.now(ZoneInfo("Asia/Tokyo")).date()

    st.set_page_config(page_title="🔥 もくもくアリーナ", layout="wide")
    st.markdown(CSS, unsafe_allow_html=True)
    with section("hero"):
        st.markdown('<div class="gem-strip" aria-hidden="true"></div>', unsafe_allow_html=True)
        st.markdown(
            '<div class="hero-bursts" aria-hidden="true">'
            '<span class="burst burst-pink rot-l">超集中!!</span>'
            '<span class="burst rot-r">連撃!!</span>'
            '<span class="burst burst-cyan rot-l">朝活!!</span></div>',
            unsafe_allow_html=True,
        )
        st.markdown('<div class="arena-title"><span class="title-line">🔥もくもく</span>'
                    '<span class="title-line">アリーナ🔥</span></div>',
                    unsafe_allow_html=True)
        st.markdown(
            '<p class="arena-sub">CR超集中連撃 ― 朝活で大当たりを狙え！ ―</p>',
            unsafe_allow_html=True,
        )
        st.markdown(
            '<div class="chip-row" aria-hidden="true">'
            '<span class="feat-chip">📅 本日の稼働速報</span>'
            '<span class="feat-chip">🎰 共同目標BONUS</span>'
            '<span class="feat-chip">🎰 出陣ファイター</span>'
            '<span class="feat-chip">⚔️ シーズンバトル</span></div>',
            unsafe_allow_html=True,
        )
        st.markdown('<div class="gem-strip" aria-hidden="true"></div>', unsafe_allow_html=True)
        refresh = st.button("更新 🔄 データを再集計する", key="refresh", width="stretch")
    if refresh:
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

    labels = build_labels(df, today)
    early_events = detect_events(df, today) if not df.empty else []
    ticker_a_cls = "ticker-rainbow" if any(e["grade"] == "S" for e in early_events) else "ticker-red"
    st.markdown(ticker_html(labels["a"], ticker_a_cls), unsafe_allow_html=True)
    if df.empty:
        with section("today"):
            st.markdown(today_panel_html(today, df, [], {}), unsafe_allow_html=True)
        st.markdown(band_html("band-flame"), unsafe_allow_html=True)
        with section("team"):
            st.markdown(team_goal_html(0.0), unsafe_allow_html=True)
        st.markdown(ticker_html(labels["b"], "ticker-gold"), unsafe_allow_html=True)
        with section("season"):
            st.markdown("## ⚔️ シーズンバトル【稼働ランキング】")
            st.markdown(period_rows_html(pd.DataFrame(), {}), unsafe_allow_html=True)
        st.markdown(ticker_html(labels["c"], "ticker-red"), unsafe_allow_html=True)
        st.markdown(band_html("band-close"), unsafe_allow_html=True)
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

    # ---------- 本日の稼働速報 ----------
    today_df = df[df["date"] == today]
    with section("today"):
        st.markdown(today_panel_html(today, today_df, order, colors), unsafe_allow_html=True)

    # ---------- イベント祝福 ----------
    rain_slot = st.empty()
    banner_slot = st.empty()
    events = early_events
    if events:
        banner_slot.markdown(band_html("band-gem") + events_html(events), unsafe_allow_html=True)
        shown = st.session_state.setdefault("shown_event_ids", set())
        new_s = [e for e in events if e["grade"] == "S" and e["id"] not in shown]
        if new_s:
            rain_slot.markdown(
                rain_html(2.0 if balloons_now else 0.0), unsafe_allow_html=True
            )
            shown.update(e["id"] for e in new_s)

    # ---------- 共同目標 ----------
    st.markdown(band_html("band-flame"), unsafe_allow_html=True)
    with section("team"):
        st.markdown(team_goal_html(float(df["duration_hours"].sum())), unsafe_allow_html=True)

    # ---------- ファイターカード ----------
    st.markdown(ticker_html(labels["b"], "ticker-gold"), unsafe_allow_html=True)
    with section("fighter"):
        st.markdown("## 🎰 出陣ファイター")
        st.markdown(fighter_cards_html(ranking, colors), unsafe_allow_html=True)

    # ---------- 週間・月間 ----------
    st.markdown(band_html("band-gem"), unsafe_allow_html=True)
    season_ctx = section("season")
    season_ctx.__enter__()
    st.markdown("## ⚔️ シーズンバトル【稼働ランキング】")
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
        st.markdown(period_rows_html(monthly, colors), unsafe_allow_html=True)
    season_ctx.__exit__(None, None, None)

    # ---------- 全体サマリー ----------
    st.markdown(ticker_html(labels["c"], "ticker-red"), unsafe_allow_html=True)
    status_ctx = section("status")
    status_ctx.__enter__()
    st.markdown('<div class="hero-bursts" aria-hidden="true"><span class="burst burst-cyan rot-l">全開!!</span>'
                '<span class="burst rot-r">集計!!</span></div>', unsafe_allow_html=True)
    st.markdown("## ⚡ 全体ステータス")
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("総もくもく時間", f"{fmt_total_h(df['duration_hours'].sum())} 時間")
    c2.metric("総参戦回数", f"{len(df)} 回")
    week_total = df[(df["date"] >= week_start) & (df["date"] <= today)]["duration_hours"].sum()
    c3.metric("今週のチーム合計", labels.get("week_total_label", f"{fmt_total_h(week_total)} 時間"))
    best_day = df.groupby("date")["duration_hours"].sum().max()
    c4.metric("1日の最大合計", f"{fmt_total_h(best_day)} 時間")

    cheer = random.Random(today.isoformat()).choice(
        [
            "今日の積み上げが、大当たりへの近道！",
            "布団の誘惑を振り切って、激熱スタート！",
            "積み上げは裏切らない！次の連チャンへ！",
            "みんなの積み上げで、アリーナが虹色に光る！",
        ]
    )
    st.markdown(f'<div class="cheer-plaque">📣 {cheer}</div>', unsafe_allow_html=True)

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
    status_ctx.__exit__(None, None, None)

    # ---------- ユーザー別 ----------
    st.markdown(band_html("band-flame"), unsafe_allow_html=True)
    user_ctx = section("user")
    user_ctx.__enter__()
    user_list = list(ranking["key"])
    user_tabs = st.tabs([f"👤 {md_escape(u)}" for u in user_list])
    for tab, user_name in zip(user_tabs, user_list):
        with tab:
            r = ranking[ranking["key"] == user_name].iloc[0]
            st.markdown(
                f"<h3>{esc(user_name)} さん ― {esc(r['title'])}</h3>",
                unsafe_allow_html=True,
            )
            user_df = df[df["key"] == user_name].sort_values("start", ascending=False)
            total_h = user_df["duration_hours"].sum()
            avg_h = user_df["duration_hours"].mean()
            count = len(user_df)

            col1, col2, col3, col4 = st.columns(4)
            col1.metric("総稼働時間", fmt_duration(total_h) if total_h < 1 else f"{fmt_total_h(total_h)} 時間")
            col2.metric("平均稼働時間", fmt_duration(avg_h))
            col3.metric("もくもく回数", f"{count} 回")
            col4.metric("連続参戦", f"🔥 {int(r['streak'])} 日" if r["streak"] > 0 else "―")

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
                f" 📈 前の7日より +{fmt_duration(last7 - prev7)}"
                if last7 > prev7 + EPS
                else ""
            )
            st.markdown(f"### 🪞 昨日の自分との対決: 直近7日 {fmt_duration(last7)}{compare}")

            st.markdown("### 📅 参戦ヒートマップ（直近12週）")
            st.caption("左が11週前・右が今週、上から月曜〜日曜。明るいほど長く参戦した日です。")
            daily_hours = user_df.groupby("date")["duration_hours"].sum().to_dict()
            st.markdown(heatmap_html(daily_hours, today), unsafe_allow_html=True)

            st.write("### 📈 月別・日別の稼働推移")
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
                        color_discrete_sequence=["#ff2e88"],
                    )
                    fig_monthly_sum.update_xaxes(type="category")
                    st.plotly_chart(
                        neon_fig(fig_monthly_sum, "#ff2e88"), use_container_width=True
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
                        color_discrete_sequence=["#00ff9d"],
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
                        color_discrete_sequence=["#ffe600"],
                    )
                    fig_monthly_cnt.update_xaxes(type="category")
                    st.plotly_chart(
                        neon_fig(fig_monthly_cnt, "#ffe600"), use_container_width=True
                    )

    user_ctx.__exit__(None, None, None)
    st.markdown(band_html("band-gem"), unsafe_allow_html=True)
    with section("timeline"):
        st.markdown('<div class="hero-bursts" aria-hidden="true"><span class="burst burst-pink rot-r">記録!!</span></div>',
                    unsafe_allow_html=True)
        st.markdown("## 🕐 稼働タイムライン")
        with st.expander("稼働タイムライン"):
            st.dataframe(df)
    st.markdown(band_html("band-close"), unsafe_allow_html=True)


if __name__ == "__main__":
    main()
