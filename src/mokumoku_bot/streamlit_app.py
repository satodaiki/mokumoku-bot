import asyncio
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

load_dotenv()

TOKEN = os.environ["DISCORD_TOKEN"]
CHANNEL_ID = int(os.environ["DISCORD_CHANNEL_ID"])

NEON = ["#ff2e88", "#00e5ff", "#ffe600", "#7c4dff", "#00ff9d", "#ff6d00"]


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


def title_for(total_h: float, count: int, streak: int) -> str:
    """称号判定。ドパガキは称号で回る。"""
    if total_h >= 500:
        return "👑 もくもくの神"
    if total_h >= 200:
        return "🔥 朝活の鬼"
    if total_h >= 100:
        return "💎 もくもくマスター"
    if streak >= 7:
        return "⚡ 連続参戦の化身"
    if total_h >= 50:
        return "🚀 もくもく戦士"
    if count >= 30:
        return "🎯 常連ハンター"
    if total_h >= 10:
        return "🌱 もくもく見習い"
    return "🐣 ひよっこ"


def current_streak(dates: set) -> int:
    """今日または昨日から遡る連続参加日数"""
    today = datetime.now(ZoneInfo('Asia/Tokyo')).date()
    start = today if today in dates else today - timedelta(days=1)
    streak = 0
    d = start
    while d in dates:
        streak += 1
        d -= timedelta(days=1)
    return streak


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


# Streamlitアプリ
st.set_page_config(page_title="🔥 もくもくアリーナ", layout="wide")

st.markdown(
    """
    <style>
    .stApp {
        background: radial-gradient(circle at 20% 0%, #2a0a4a 0%, #0b0018 55%, #000000 100%);
        color: #ffffff;
    }
    .arena-title {
        font-size: 3.2rem;
        font-weight: 900;
        text-align: center;
        background: linear-gradient(90deg, #ff2e88, #ffe600, #00e5ff, #7c4dff, #ff2e88);
        background-size: 300% 100%;
        -webkit-background-clip: text;
        background-clip: text;
        color: transparent;
        animation: shine 4s linear infinite;
        text-shadow: none;
        margin-bottom: 0;
    }
    @keyframes shine {
        0% { background-position: 0% 50%; }
        100% { background-position: 300% 50%; }
    }
    .arena-sub {
        text-align: center;
        font-size: 1.1rem;
        color: #ffd54f;
        font-weight: 700;
        margin-top: 0;
    }
    .podium {
        border-radius: 16px;
        padding: 18px 10px;
        text-align: center;
        background: rgba(255,255,255,0.06);
        border: 2px solid rgba(255,255,255,0.15);
    }
    .podium-1 {
        border-color: #ffd700;
        box-shadow: 0 0 28px rgba(255,215,0,0.75);
        transform: scale(1.05);
    }
    .podium-2 { border-color: #c0c0c0; box-shadow: 0 0 18px rgba(192,192,192,0.5); }
    .podium-3 { border-color: #cd7f32; box-shadow: 0 0 18px rgba(205,127,50,0.5); }
    .podium .medal { font-size: 2.6rem; }
    .podium .name { font-size: 1.5rem; font-weight: 900; }
    .podium .hours { font-size: 2rem; font-weight: 900; color: #00e5ff; }
    .podium .badge { font-size: 1rem; color: #ffe600; font-weight: 700; }
    div[data-testid="stMetric"] {
        background: rgba(255,255,255,0.06);
        border: 1px solid rgba(0,229,255,0.45);
        border-radius: 14px;
        padding: 12px;
        box-shadow: 0 0 14px rgba(0,229,255,0.25);
    }
    div[data-testid="stMetricValue"] { font-size: 2.4rem; font-weight: 900; color: #ffe600; }
    </style>
    """,
    unsafe_allow_html=True,
)

st.markdown('<p class="arena-title">🔥 もくもくアリーナ 🔥</p>', unsafe_allow_html=True)
st.markdown(
    '<p class="arena-sub">朝活バトルロイヤル ― 今日も積み上げた者だけが光る ―</p>',
    unsafe_allow_html=True,
)

if st.button("更新 🔄 データを再集計する"):
    with get_db_session() as sess:
        asyncio.run(init_history(sess, TOKEN, CHANNEL_ID))
        st.cache_data.clear()  # キャッシュを削除
        st.rerun()  # スクリプトを再実行（画面更新）

with get_db_session() as sess:
    data = get_all_histories(sess)

intervals = aggregate_time_intervals(data)
df = pd.DataFrame(intervals)

# データが存在する場合のみ表示
if not df.empty:
    # 開幕紙吹雪（セッション初回のみ）
    if not st.session_state.get('celebrated'):
        st.balloons()
        st.session_state['celebrated'] = True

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
    ranking["streak"] = [
        current_streak(set(df[df["key"] == u]["date"])) for u in ranking["key"]
    ]
    ranking["title"] = [
        title_for(r.total_h, r.count, r.streak) for r in ranking.itertuples()
    ]

    st.markdown("## 🏆 総稼働時間ランキング")
    medals = ["🥇", "🥈", "🥉"]
    top = ranking.head(3)
    cols = st.columns(max(len(top), 1))
    # 表彰台は 2位・1位・3位 の順に並べる
    order = [1, 0, 2] if len(top) >= 3 else list(range(len(top)))
    for col, idx in zip(cols, order):
        if idx >= len(top):
            continue
        r = top.iloc[idx]
        with col:
            st.markdown(
                f"""
                <div class="podium podium-{idx + 1}">
                    <div class="medal">{medals[idx]}</div>
                    <div class="name">{escape(str(r['key']))}</div>
                    <div class="hours">{r['total_h']:.1f} 時間</div>
                    <div class="badge">{r['title']}</div>
                    <div>{int(r['count'])} 回参戦 / 🔥{int(r['streak'])}日連続</div>
                </div>
                """,
                unsafe_allow_html=True,
            )

    if len(ranking) > 3:
        st.markdown("### 4位以下 ― ここから這い上がれ")
        rest = ranking.iloc[3:].copy()
        rest.index = range(4, 4 + len(rest))
        st.dataframe(
            rest.rename(
                columns={
                    "key": "名前",
                    "total_h": "総稼働時間(h)",
                    "count": "回数",
                    "streak": "連続日数",
                    "title": "称号",
                    "last_date": "最終参戦日",
                }
            ),
            use_container_width=True,
        )

    # ---------- 全体サマリー ----------
    st.markdown("## ⚡ 全体ステータス")
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("総もくもく時間", f"{df['duration_hours'].sum():.1f} 時間")
    c2.metric("総参戦回数", f"{len(df)} 回")
    c3.metric("戦士の人数", f"{df['key'].nunique()} 人")
    best_day = df.groupby("date")["duration_hours"].sum().max()
    c4.metric("1日の最大合計", f"{best_day:.1f} 時間")

    cheer = random.Random(datetime.now(ZoneInfo('Asia/Tokyo')).date().isoformat()).choice(
        [
            "今日の1時間が、未来の自分を救う！",
            "布団の誘惑に勝った者だけがここにいる！",
            "積み上げは裏切らない！",
            "ランキングは嘘をつかない！",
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
    st.plotly_chart(neon_fig(fig_bar, "#00e5ff"), use_container_width=True)

    # ユーザーごとの棒グラフ
    user_list = list(ranking["key"])  # ランキング順
    user_tabs = st.tabs([f"👤 {u}" for u in user_list])
    for tab, user_name in zip(user_tabs, user_list):
        with tab:
            r = ranking[ranking["key"] == user_name].iloc[0]
            st.subheader(f"{user_name} さん ― {r['title']}")

            user_df = df.sort_values("start", ascending=False)[df["key"] == user_name]

            col1, col2, col3, col4 = st.columns(4)
            total_h = user_df["duration_hours"].sum()
            avg_h = user_df["duration_hours"].mean()
            count = len(user_df)

            col1.metric("総稼働時間", f"{total_h:.1f} 時間")
            col2.metric("平均稼働時間", f"{avg_h:.1f} 時間")
            col3.metric("もくもく回数", f"{count} 回")
            col4.metric("連続参戦", f"🔥 {int(r['streak'])} 日")

            st.write("### 📈 月別・日別の稼働推移")

            view_mode = st.radio(
                f"表示単位 ({user_name})",
                ["日別", "月別"],
                horizontal=True,
                key=f"radio_{user_name}",
            )

            if view_mode == "日別":
                user_daily = (
                    user_df.groupby("date")["duration_hours"].sum().reset_index()
                )
                fig_daily = px.area(
                    user_daily,
                    x="date",
                    y="duration_hours",
                    title=f"{user_name} さんの稼働推移",
                    labels={"duration_hours": "時間(h)", "date": "日付"},
                    color_discrete_sequence=["#00e5ff"],
                )
                fig_daily.update_traces(mode='lines+markers')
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
                        title=f"{user_name} さんの月別合計稼働時間",
                        labels={"total_h": "合計時間(h)", "month": "年月"},
                        color_discrete_sequence=["#ff2e88"],
                    )
                    fig_monthly_sum.update_xaxes(type="category")
                    st.plotly_chart(neon_fig(fig_monthly_sum, "#ff2e88"), use_container_width=True)

                with m_tab2:
                    fig_monthly_avg = px.line(
                        user_monthly,
                        x="month",
                        y="avg_h",
                        markers=True,
                        text=[f"{v:.2f}h" for v in user_monthly["avg_h"]],
                        title=f"{user_name} さんの月別平均稼働時間",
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
                        title=f"{user_name} さんの月別稼働回数",
                        labels={"count": "回数", "month": "年月"},
                        color_discrete_sequence=["#ffe600"],
                    )
                    fig_monthly_cnt.update_xaxes(type="category")
                    st.plotly_chart(neon_fig(fig_monthly_cnt, "#ffe600"), use_container_width=True)

    # タイムライン
    st.subheader("稼働タイムライン")
    st.dataframe(df)
else:
    st.write("データが存在しません")
