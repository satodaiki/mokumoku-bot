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
USER_COLORS = ["#ff2e88", "#00ff9d", "#7c4dff", "#ff6d00", "#448aff", "#ff5252"]
EPS = 1e-9  # 浮動小数点誤差の許容値
AURA_NAMES = ["通常", "点火", "燃焼", "覚醒", "超覚醒MAX"]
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
            f'<div class="arena-panel awake-0"><div class="panel-title">📅 {date_label} 本日の稼働速報</div>'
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
        f'<div class="arena-panel awake-{stage}"><div class="panel-title">📅 {date_label} 本日の稼働速報</div>'
        f'<div class="panel-main">{flames} {n}人が参戦 ― アリーナ{stage_name}！ 合計 {fmt_duration(total)}</div>'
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
        f'<div class="arena-panel team-panel"><div class="panel-title">🎰 共同目標BONUS ― みんなの積み上げ</div>'
        f'<div class="panel-main">累計 {fmt_total_h(team_total)}時間 / 次の節目 {int(next_step)}時間まであと{fmt_remaining(next_step - team_total)}</div>'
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
        cards.append(
            f'<div class="fighter aura-{stage}{first_cls}">'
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
        rows.append(
            f'<div class="period-row"><div class="period-head"><span class="medal">{medal}</span>'
            f'<span class="period-name">{esc(r.key)}</span>'
            f'<span class="period-hours">{fmt_duration(r.total_h)}{king}</span></div>'
            f'<div class="xp-bar"><div class="xp-fill" style="width:{width:.1f}%;box-shadow:inset 0 0 0 2px {colors[r.key]},0 0 14px rgba(255,215,0,0.8)"></div></div>'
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


CSS = """
<style>
/* ===== パチンコチラシ風: 虹×金×光線×宝石（演出・デザインのみ） ===== */
.stApp { color: #ffffff;
  background:
    radial-gradient(circle at 50% -10%, rgba(255,230,0,0.55) 0%, rgba(255,46,136,0.35) 28%, transparent 55%),
    radial-gradient(circle at 0% 30%, rgba(0,229,255,0.35) 0%, transparent 45%),
    radial-gradient(circle at 100% 60%, rgba(124,77,255,0.45) 0%, transparent 50%),
    repeating-conic-gradient(from 0deg at 50% -20%, rgba(255,215,0,0.13) 0deg 6deg, transparent 6deg 12deg),
    linear-gradient(180deg, #2a0a4a 0%, #12002e 45%, #000000 100%);
  background-attachment: fixed; }
.gem-strip { height: 18px; margin: 6px 0; border-radius: 999px;
  background:
    radial-gradient(circle at 9px 50%, #ff2e88 0 5px, #ffd700 6px 8px, transparent 9px),
    radial-gradient(circle at 9px 50%, #00e5ff 0 5px, #ffd700 6px 8px, transparent 9px),
    linear-gradient(90deg, #8a5a00, #ffd700, #fff3b0, #ffd700, #8a5a00);
  background-size: 54px 18px, 54px 18px, 100% 100%;
  background-position: 0 0, 27px 0, 0 0; background-repeat: repeat-x, repeat-x, no-repeat;
  box-shadow: 0 0 16px rgba(255,215,0,0.8), inset 0 2px 3px rgba(255,255,255,0.8); }
.arena-title { font-size: clamp(2rem, 9vw, 3.6rem); font-weight: 900; text-align: center;
  letter-spacing: 0.02em; line-height: 1.15; color: #ffd700;
  background: linear-gradient(180deg, #fff9c4 0%, #ffe600 22%, #ff9100 45%, #ff2e88 68%, #7c4dff 88%, #00e5ff 100%);
  background-size: 100% 220%;
  -webkit-background-clip: text; background-clip: text; -webkit-text-fill-color: transparent;
  -webkit-text-stroke: 2px rgba(255,215,0,0.9);
  filter: drop-shadow(0 3px 0 #7a2d00) drop-shadow(0 6px 0 rgba(0,0,0,0.55)) drop-shadow(0 0 18px rgba(255,46,136,0.75));
  animation: title-shine 3.2s ease-in-out infinite alternate; margin: 4px 0; overflow-wrap: anywhere; }
@keyframes title-shine { 0% { background-position: 50% 0%; } 100% { background-position: 50% 100%; } }
.arena-sub { text-align: center; font-size: clamp(1rem, 4.5vw, 1.3rem); font-weight: 900; margin: 2px 0 8px;
  color: #ffe600; text-shadow: 0 2px 0 #7a2d00, 0 0 14px rgba(255,230,0,0.9); overflow-wrap: anywhere; }
/* 金・虹の二重枠（background多重レイヤー） */
.arena-panel, .fighter, .period-row { border-radius: 16px; border: 3px solid transparent;
  background:
    linear-gradient(160deg, rgba(24,0,48,0.96), rgba(8,0,24,0.97)) padding-box,
    linear-gradient(135deg, #fff3b0, #ffd700 22%, #ff2e88 48%, #00e5ff 72%, #ffd700) border-box;
  box-shadow: 0 0 22px rgba(255,215,0,0.45), inset 0 0 24px rgba(124,77,255,0.35);
  min-width: 0; overflow-wrap: anywhere; position: relative; }
.arena-panel { padding: 16px; margin: 12px 0; }
.arena-panel::after, .fighter::after { content: ""; position: absolute; inset: 0; border-radius: 13px;
  pointer-events: none; z-index: 0; }
.arena-panel > *, .fighter > * { position: relative; z-index: 1; }
.arena-panel::after, .fighter::after {
  background: linear-gradient(115deg, rgba(255,255,255,0.22) 0%, transparent 32%),
    radial-gradient(circle at 12px 12px, rgba(255,46,136,0.95) 0 4px, rgba(255,215,0,0.9) 5px 7px, transparent 8px),
    radial-gradient(circle at calc(100% - 12px) 12px, rgba(0,229,255,0.95) 0 4px, rgba(255,215,0,0.9) 5px 7px, transparent 8px); }
.awake-1 { box-shadow: 0 0 26px rgba(255,109,0,0.8), inset 0 0 24px rgba(255,109,0,0.3); }
.awake-2 { box-shadow: 0 0 32px rgba(255,46,136,0.9), inset 0 0 26px rgba(255,46,136,0.35); }
.awake-3 { box-shadow: 0 0 42px rgba(0,229,255,0.95), 0 0 70px rgba(255,230,0,0.5), inset 0 0 28px rgba(0,229,255,0.35); }
.team-panel { box-shadow: 0 0 30px rgba(0,255,157,0.65), 0 0 50px rgba(255,215,0,0.4), inset 0 0 24px rgba(0,255,157,0.25); }
.panel-title { font-size: 1.2rem; font-weight: 900; color: #ffffff;
  text-shadow: 0 2px 0 #4a148c, 0 0 12px rgba(255,46,136,0.8); }
.panel-main { font-size: clamp(1.3rem, 5.5vw, 1.7rem); font-weight: 900; margin: 6px 0; color: #ffe600;
  text-shadow: 0 2px 0 #7a2d00, 0 0 16px rgba(255,230,0,0.85); }
.panel-note { font-size: 0.88rem; color: #e1f5fe; margin-top: 6px; }
.chips { display: flex; flex-wrap: wrap; gap: 8px; margin: 8px 0; }
.chip { border: 2px solid #ffd700; border-radius: 999px; padding: 4px 12px; font-weight: 900; color: #ffffff;
  background: linear-gradient(180deg, rgba(74,20,140,0.95), rgba(0,0,0,0.9));
  box-shadow: 0 0 12px rgba(255,215,0,0.65), inset 0 1px 2px rgba(255,255,255,0.7); overflow-wrap: anywhere; }
.event-banner { border-radius: 14px; padding: 16px 14px; margin: 12px 0; text-align: center;
  font-size: clamp(1.25rem, 5.5vw, 1.6rem); font-weight: 900; overflow-wrap: anywhere;
  position: relative; overflow: hidden; border: 3px solid #ffd700; }
.event-s { color: #1a0033;
  background:
    radial-gradient(circle at 14px 14px, #ffffff 0 4px, #ffd700 5px 8px, transparent 9px),
    repeating-conic-gradient(from 0deg at 50% 50%, rgba(255,255,255,0.35) 0deg 8deg, transparent 8deg 16deg),
    linear-gradient(90deg, #ff2e88, #ffe600, #00ff9d, #00e5ff, #ff2e88);
  background-size: 44px 28px, 100% 100%, 220% 100%;
  box-shadow: 0 0 38px rgba(255,230,0,0.95), 0 0 70px rgba(255,46,136,0.7);
  animation: event-glow 1.6s ease-in-out infinite alternate; }
.event-a { color: #ffffff;
  background:
    radial-gradient(circle at 14px 14px, #ffe600 0 4px, #ff6d00 5px 8px, transparent 9px),
    linear-gradient(rgba(0,0,0,0.38), rgba(0,0,0,0.38)),
    linear-gradient(90deg, #b71c1c, #ff2e88, #ff6d00);
  background-size: 44px 28px, 100% 100%, 100% 100%;
  text-shadow: 0 2px 0 rgba(0,0,0,0.6);
  box-shadow: 0 0 28px rgba(255,46,136,0.9); }
@keyframes event-glow { 0% { background-position: 0 0, 0 0, 0% 50%; filter: brightness(1); }
  100% { background-position: 0 0, 0 0, 100% 50%; filter: brightness(1.18); } }
.event-badge { display: inline-block; padding: 2px 14px; margin: 2px 4px; border-radius: 999px;
  background: linear-gradient(180deg, #fff9c4, #ffd700 55%, #ff9100); color: #4a1000;
  border: 2px solid #ffffff; box-shadow: 0 0 16px rgba(255,215,0,0.95), inset 0 1px 2px #ffffff;
  text-shadow: none; }
.emoji-rain { position: fixed; inset: 0; pointer-events: none; z-index: 9999; overflow: hidden; }
.emoji-rain span { position: absolute; top: -8vh; font-size: 2rem; opacity: 0;
  animation: rain-fall 1.8s ease-in 1 forwards; }
@keyframes rain-fall { 0% { transform: translateY(0) rotate(0deg); opacity: 1; }
  100% { transform: translateY(115vh) rotate(300deg); opacity: 0.9; } }
.fighter-grid { display: grid; grid-template-columns: 1fr; gap: 16px; margin: 12px 0; }
@media (min-width: 900px) { .fighter-grid { grid-template-columns: 1fr 1fr; } }
.fighter { padding: 16px; isolation: isolate; }
.fighter-first { background:
    linear-gradient(160deg, rgba(58,32,0,0.97), rgba(24,8,0,0.97)) padding-box,
    linear-gradient(135deg, #ffffff, #ffd700 25%, #ff9100 50%, #ffd700 75%, #fff3b0) border-box;
  box-shadow: 0 0 40px rgba(255,215,0,0.95), 0 0 80px rgba(255,145,0,0.55), inset 0 0 30px rgba(255,215,0,0.3); }
.aura-1 { box-shadow: 0 0 20px rgba(255,109,0,0.75), inset 0 0 20px rgba(255,109,0,0.25); }
.aura-2 { box-shadow: 0 0 28px rgba(255,46,136,0.9), inset 0 0 22px rgba(255,46,136,0.3); }
.aura-3 { box-shadow: 0 0 36px rgba(0,229,255,0.95), inset 0 0 24px rgba(0,229,255,0.3); }
.aura-4 { box-shadow: 0 0 44px rgba(0,255,157,0.95), 0 0 80px rgba(255,230,0,0.5); overflow: hidden; }
.aura-4::before { content: ""; position: absolute; inset: -60%; z-index: -1;
  background: conic-gradient(from 0deg, transparent, rgba(0,255,157,0.4), transparent, rgba(255,46,136,0.4), transparent, rgba(255,230,0,0.4), transparent);
  animation: aura-spin 5s linear 2; }
@keyframes aura-spin { to { transform: rotate(360deg); } }
.fighter.fighter-first { box-shadow: 0 0 40px rgba(255,215,0,0.95), 0 0 80px rgba(255,145,0,0.55), inset 0 0 30px rgba(255,215,0,0.3); }
.fighter-head { display: flex; align-items: baseline; gap: 8px; flex-wrap: wrap; }
.medal { font-size: 2rem; filter: drop-shadow(0 0 8px rgba(255,215,0,0.9)); }
.fighter-name { font-size: 1.5rem; font-weight: 900; min-width: 0; overflow-wrap: anywhere;
  text-shadow: 0 2px 0 rgba(0,0,0,0.85), 0 0 12px rgba(255,255,255,0.35); }
.fighter-hours { margin-left: auto; font-size: clamp(1.7rem, 7vw, 2.3rem); font-weight: 900; color: #ffd700;
  background: linear-gradient(180deg, #fff9c4, #ffe600 40%, #ff9100 75%, #ffd700);
  -webkit-background-clip: text; background-clip: text; -webkit-text-fill-color: transparent;
  filter: drop-shadow(0 2px 0 #7a2d00) drop-shadow(0 0 12px rgba(255,215,0,0.8)); }
.fighter-title { font-size: 1.1rem; color: #ffe600; font-weight: 900; margin: 4px 0;
  text-shadow: 0 1px 0 rgba(0,0,0,0.8), 0 0 10px rgba(255,230,0,0.6); }
.aura-label { color: #e1f5fe; font-size: 0.92rem; }
.xp-row { display: flex; align-items: center; gap: 8px; margin: 8px 0; flex-wrap: wrap; }
.lvup { color: #00ff9d; font-weight: 900; text-shadow: 0 0 10px rgba(0,255,157,0.9); }
.lv { font-weight: 900; color: #00ff9d; white-space: nowrap; text-shadow: 0 0 10px rgba(0,255,157,0.8); }
.xp-bar { flex: 1; min-width: 120px; display: flex; height: 18px; border-radius: 999px; overflow: hidden;
  background: rgba(0,0,0,0.65); border: 1px solid rgba(255,215,0,0.7);
  box-shadow: inset 0 2px 4px rgba(0,0,0,0.8), 0 0 10px rgba(255,215,0,0.4); }
.xp-fill { height: 100%;
  background: linear-gradient(180deg, rgba(255,255,255,0.85), transparent 45%),
    linear-gradient(90deg, #00e5ff, #00ff9d, #ffe600);
  box-shadow: 0 0 14px rgba(0,229,255,0.9); }
.xp-today { background: linear-gradient(180deg, rgba(255,255,255,0.9), transparent 45%),
    linear-gradient(90deg, #ffe600, #ff6d00, #ff2e88); }
.team-fill { background: linear-gradient(180deg, rgba(255,255,255,0.85), transparent 45%),
    linear-gradient(90deg, #00ff9d, #ffe600, #ff9100); }
.xp-remain { font-size: 0.92rem; font-weight: 800; white-space: nowrap; color: #ffffff; }
.fighter-sub { display: flex; flex-wrap: wrap; gap: 6px 14px; font-size: 0.97rem; color: #ffffff; }
.next-title.hot { color: #ffe600; font-weight: 900; text-shadow: 0 0 12px rgba(255,230,0,0.9); }
.rival { color: #ff8a80; font-weight: 900; }
.streak { font-weight: 900; color: #ffcc80; text-shadow: 0 0 10px rgba(255,109,0,0.85); }
.period-row { padding: 12px 14px; margin: 10px 0; }
.period-head { display: flex; align-items: baseline; gap: 8px; flex-wrap: wrap; margin-bottom: 8px; }
.period-name { font-size: 1.25rem; font-weight: 900; min-width: 0; overflow-wrap: anywhere; color: #ffffff;
  text-shadow: 0 2px 0 rgba(0,0,0,0.85); }
.period-hours { margin-left: auto; font-size: clamp(1.3rem, 5.5vw, 1.7rem); font-weight: 900; color: #ffd700;
  text-shadow: 0 2px 0 #7a2d00, 0 0 14px rgba(255,215,0,0.85); }
.dots { display: flex; gap: 6px; margin-top: 8px; }
.dot { flex: 1; text-align: center; padding: 4px 0; border-radius: 999px; font-size: 0.85rem;
  border: 1px solid rgba(255,215,0,0.55); color: #b0bec5; background: rgba(0,0,0,0.55); }
.dot.on { color: #ffffff; font-weight: 900; border-color: #ffd700;
  background: radial-gradient(circle at 50% 35%, #fff9c4, #ff9100 55%, #bf360c);
  box-shadow: 0 0 14px rgba(255,145,0,0.95); text-shadow: 0 1px 2px rgba(0,0,0,0.7); }
.dot.today { border: 2px solid #ffffff; }
.badge-chips { display: flex; flex-wrap: wrap; gap: 8px; margin: 8px 0; }
.badge-chip { border: 2px solid #ffd700; color: #ffe600; border-radius: 999px; padding: 4px 12px;
  font-weight: 900; background: linear-gradient(180deg, rgba(74,20,140,0.95), rgba(0,0,0,0.9));
  box-shadow: 0 0 14px rgba(255,215,0,0.7), inset 0 1px 2px rgba(255,255,255,0.7); }
.heatmap { display: grid; grid-template-rows: repeat(7, 14px); grid-auto-flow: column;
  grid-auto-columns: 14px; gap: 3px; overflow-x: auto; padding: 6px 0; }
.heat-cell { width: 14px; height: 14px; border-radius: 3px; background: rgba(255,255,255,0.14); }
.heat-cell.h1 { background: rgba(255,145,0,0.65); }
.heat-cell.h2 { background: #ff9100; box-shadow: 0 0 7px rgba(255,145,0,0.85); }
.heat-cell.h3 { background: linear-gradient(180deg, #fff9c4, #ffd700); box-shadow: 0 0 10px rgba(255,215,0,0.95); }
.heat-cell.future { background: transparent; }
.stApp h1, .stApp h2, .stApp h3, [data-testid="stMetricLabel"] { color: #ffffff;
  text-shadow: 0 2px 0 rgba(74,20,140,0.9), 0 0 14px rgba(255,46,136,0.55); }
div[data-testid="stMetric"] { border-radius: 14px; padding: 12px; border: 2px solid transparent;
  background: linear-gradient(160deg, rgba(24,0,48,0.96), rgba(8,0,24,0.97)) padding-box,
    linear-gradient(135deg, #ffd700, #ff2e88, #00e5ff) border-box;
  box-shadow: 0 0 20px rgba(255,215,0,0.5); }
div[data-testid="stMetricValue"] { font-size: clamp(1.8rem, 7vw, 2.4rem); font-weight: 900; color: #ffd700;
  text-shadow: 0 2px 0 #7a2d00, 0 0 16px rgba(255,215,0,0.85); }
.stApp button:not(.modebar-btn) { border: 2px solid #ffd700 !important; font-weight: 900 !important;
  box-shadow: 0 0 14px rgba(255,215,0,0.6); }
@media (max-width: 600px) { .stApp { background-attachment: scroll; }
  div[data-testid="stMetric"] { padding: 8px; }
  div[data-testid="stMetricValue"] { font-size: 1.35rem; } }
@media (prefers-reduced-motion: reduce) {
  .arena-title, .aura-4::before, .emoji-rain span, .event-s { animation: none !important; transition: none !important; }
  .emoji-rain { display: none; }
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
    st.markdown('<div class="gem-strip" aria-hidden="true"></div>', unsafe_allow_html=True)
    st.markdown('<p class="arena-title">🔥 もくもくアリーナ 🔥</p>', unsafe_allow_html=True)
    st.markdown(
        '<p class="arena-sub">CR超集中連撃 ― 朝活で大当たりを狙え！ ―</p>',
        unsafe_allow_html=True,
    )
    st.markdown('<div class="gem-strip" aria-hidden="true"></div>', unsafe_allow_html=True)

    if st.button("更新 🔄 データを再集計する"):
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
        st.markdown("## ⚔️ シーズンバトル【稼働ランキング】")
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

    # ---------- 本日の稼働速報 ----------
    today_df = df[df["date"] == today]
    st.markdown(today_panel_html(today, today_df, order, colors), unsafe_allow_html=True)

    # ---------- イベント祝福 ----------
    rain_slot = st.empty()
    banner_slot = st.empty()
    events = detect_events(df, today)
    if events:
        banner_slot.markdown(events_html(events), unsafe_allow_html=True)
        shown = st.session_state.setdefault("shown_event_ids", set())
        new_s = [e for e in events if e["grade"] == "S" and e["id"] not in shown]
        if new_s:
            rain_slot.markdown(
                rain_html(2.0 if balloons_now else 0.0), unsafe_allow_html=True
            )
            shown.update(e["id"] for e in new_s)

    # ---------- 共同目標 ----------
    st.markdown(team_goal_html(float(df["duration_hours"].sum())), unsafe_allow_html=True)

    # ---------- ファイターカード ----------
    st.markdown("## 🎰 出陣ファイター")
    st.markdown(fighter_cards_html(ranking, colors), unsafe_allow_html=True)

    # ---------- 週間・月間 ----------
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

    # ---------- 全体サマリー ----------
    st.markdown("## ⚡ 全体ステータス")
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("総もくもく時間", f"{fmt_total_h(df['duration_hours'].sum())} 時間")
    c2.metric("総参戦回数", f"{len(df)} 回")
    week_total = df[(df["date"] >= week_start) & (df["date"] <= today)]["duration_hours"].sum()
    c3.metric("今週のチーム合計", f"{fmt_total_h(week_total)} 時間")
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
    st.markdown(f"### 📣 {cheer}")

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
    st.plotly_chart(neon_fig(fig_bar, "#00e5ff"), use_container_width=True, config={"displayModeBar": False})

    # ---------- ユーザー別 ----------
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
                st.plotly_chart(neon_fig(fig_daily), use_container_width=True, config={"displayModeBar": False})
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
                        neon_fig(fig_monthly_sum, "#ff2e88"), use_container_width=True, config={"displayModeBar": False}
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
                    st.plotly_chart(neon_fig(fig_monthly_avg), use_container_width=True, config={"displayModeBar": False})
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
                        neon_fig(fig_monthly_cnt, "#ffe600"), use_container_width=True, config={"displayModeBar": False}
                    )

    with st.expander("稼働タイムライン"):
        st.dataframe(df)


if __name__ == "__main__":
    main()
