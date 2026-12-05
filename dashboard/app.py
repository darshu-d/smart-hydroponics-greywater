"""Streamlit dashboard for the greywater hydroponic tower (simulated data).

Run:  .venv\\Scripts\\python.exe -m streamlit run dashboard/app.py
"""
import sys
from pathlib import Path

import pandas as pd
import plotly.graph_objects as go
import streamlit as st
from plotly.subplots import make_subplots

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from hydro.anomaly import detect_rules, score          # noqa: E402
from hydro.config import CROPS, SYSTEM                  # noqa: E402
from hydro.simulator import control_summary, simulate   # noqa: E402
from hydro.water_balance import water_balance           # noqa: E402

BLUE, GREEN, ORANGE, RED, GREY = "#257de0", "#2e9e5b", "#e08a25", "#d64545", "#8a94a6"
BAND = "rgba(46,158,91,0.10)"

st.set_page_config(page_title="Smart Hydroponics + Greywater", page_icon="🌱", layout="wide")
st.markdown("""
<style>
.block-container {padding-top: 1.6rem;}
div[data-testid="stMetric"] {background:#f3f6fa; border-radius:10px; padding:12px 16px;}
div[data-testid="stMetricLabel"] p {font-size:0.85rem; color:#5b6575;}
</style>""", unsafe_allow_html=True)


@st.cache_data(show_spinner="Simulating the tower...")
def run(crop: str, days: int, seed: int, faults: bool) -> pd.DataFrame:
    df = simulate(crop, days, seed, faults=faults)
    df.attrs = dict(df.attrs)
    return df


# ---------------- sidebar ----------------
with st.sidebar:
    st.header("🌱 Tower settings")
    crop = st.selectbox("Crop", list(CROPS), format_func=str.title)
    days = st.slider("Days to simulate", 7, 30, 30)
    faults = st.toggle("Inject sensor faults", value=True,
                       help="Ultrasonic glitches, a stuck TDS module, a DHT11 dropout and a fouled pH probe.")
    seed = st.number_input("Random seed", 0, 9999, 42)
    sp = CROPS[crop]
    st.markdown(f"**Setpoints for {crop}**  \npH {sp.ph_low} – {sp.ph_high}  \n"
                f"TDS {sp.tds_low:.0f} – {sp.tds_high:.0f} ppm")
    st.caption("All data is simulated with the same control rules as the ESP8266 firmware.")

df = run(crop, days, int(seed), faults)
ctl = control_summary(df, crop)
wb = water_balance(df, df.attrs.get("harvest_kg"), crop)
flags = detect_rules(df)

# ---------------- header + KPIs ----------------
st.title("Smart Hydroponic Tower with Greywater Reuse")
st.caption(f"{days}-day simulation · {SYSTEM.plants} {crop} plants · {SYSTEM.reservoir_l:.0f} L reservoir "
           f"· {SYSTEM.greywater_tank_l:.0f} L filtered-greywater tank")

k = st.columns(6)
k[0].metric("pH in band", f"{ctl['ph_in_band_pct']}%")
k[1].metric("TDS in band", f"{ctl['tds_in_band_pct']}%")
k[2].metric("Greywater used", f"{wb['greywater_reused_l']:.0f} L",
            help="Litres of filtered, UV-treated greywater used to top up the reservoir.")
k[3].metric("From greywater", f"{wb['greywater_share_pct']:.0f}%")
if "water_saved_vs_soil_pct" in wb:
    k[4].metric("Water vs soil", f"−{wb['water_saved_vs_soil_pct']:.0f}%",
                help="Against 250 L/kg for soil-grown lettuce (Barbosa et al., 2015). Literature baseline.")
else:
    k[4].metric("Mains water saved", f"{wb['fresh_saved_vs_mains_l']:.0f} L")
if faults:
    s = score(flags["any"], df["fault"])
    k[5].metric("Faults caught", f"{100 * s['recall']:.0f}%", help=f"Precision {s['precision']:.2f}")
else:
    k[5].metric("Sensor alarms", int(flags["any"].sum()))

tab1, tab2, tab3, tab4 = st.tabs(["💧 Nutrient solution", "🚰 Water & greywater",
                                   "🌤️ Climate & light", "⚠️ Sensor health"])
x = df["timestamp"]

with tab1:
    fig = make_subplots(rows=2, cols=1, shared_xaxes=True, vertical_spacing=0.08,
                        subplot_titles=("pH", "TDS (ppm, 500 scale)"))
    for row, lo, hi, true, meas, color in [(1, sp.ph_low, sp.ph_high, "true_ph", "ph", BLUE),
                                           (2, sp.tds_low, sp.tds_high, "true_tds_ppm", "tds_ppm", ORANGE)]:
        fig.add_hrect(y0=lo, y1=hi, fillcolor=BAND, line_width=0, row=row, col=1)
        fig.add_trace(go.Scattergl(x=x, y=df[meas], name=f"{meas} sensor", mode="lines",
                                   line=dict(color=GREY, width=1), opacity=0.6), row=row, col=1)
        fig.add_trace(go.Scattergl(x=x, y=df[true], name=f"{meas} actual", mode="lines",
                                   line=dict(color=color, width=2)), row=row, col=1)
    doses = [("nutrient_dose", "Nutrient dose", ORANGE, 2, "true_tds_ppm"),
             ("ph_down_dose", "pH-down dose", RED, 1, "true_ph"),
             ("ph_up_dose", "pH-up dose", GREEN, 1, "true_ph")]
    for col, label, color, row, ycol in doses:
        d = df[df[col] == 1]
        if len(d):
            fig.add_trace(go.Scatter(x=d["timestamp"], y=d[ycol], mode="markers", name=label,
                                     marker=dict(color=color, size=7, symbol="triangle-down")),
                          row=row, col=1)
    fig.update_layout(height=560, margin=dict(l=10, r=10, t=40, b=10), legend=dict(orientation="h", y=-0.08))
    st.plotly_chart(fig, width="stretch")
    st.caption("Green bands are the crop setpoints. The grey line is what the probe reports; the coloured line "
               "is the true value inside the simulator. Triangles show dosing pulses.")

with tab2:
    c1, c2 = st.columns([3, 2])
    with c1:
        fig = make_subplots(rows=2, cols=1, shared_xaxes=True, vertical_spacing=0.08,
                            subplot_titles=("Reservoir and greywater tank (L)", "Filtered greywater turbidity (NTU)"))
        fig.add_trace(go.Scattergl(x=x, y=df["volume_l"], name="Reservoir", line=dict(color=BLUE)), row=1, col=1)
        fig.add_trace(go.Scattergl(x=x, y=df["greywater_l"], name="Greywater tank", line=dict(color=GREY)), row=1, col=1)
        r = df[df["refill_pump"] == 1]
        fig.add_trace(go.Scatter(x=r["timestamp"], y=r["volume_l"], mode="markers", name="Refill + UV on",
                                 marker=dict(color=GREEN, size=6)), row=1, col=1)
        fig.add_trace(go.Scattergl(x=x, y=df["filtered_ntu"], name="Turbidity", line=dict(color=ORANGE)), row=2, col=1)
        fig.add_hline(y=SYSTEM.max_filtered_ntu, line_dash="dash", line_color=RED, row=2, col=1,
                      annotation_text="reuse limit", annotation_position="top left")
        fig.update_layout(height=520, margin=dict(l=10, r=10, t=40, b=10), legend=dict(orientation="h", y=-0.1))
        st.plotly_chart(fig, width="stretch")
    with c2:
        st.subheader("Water balance")
        rows = [("Greywater produced (diverted sink)", wb["greywater_produced_l"]),
                ("Greywater reused in the tower", wb["greywater_reused_l"]),
                ("Mains water used", wb["fresh_water_l"]),
                ("Taken up by plants", wb["plant_uptake_l"]),
                ("Evaporated", wb["evaporation_l"])]
        if "harvest_kg" in wb:
            rows += [("Estimated harvest (kg)", wb["harvest_kg"]),
                     ("Water per kg of lettuce (L)", wb["water_l_per_kg"]),
                     ("Soil-grown baseline (L)", wb["soil_baseline_l"])]
        st.dataframe(pd.DataFrame(rows, columns=["", "Litres"]), hide_index=True, width="stretch")
        fig = go.Figure(go.Pie(labels=["Greywater", "Mains"], values=[wb["greywater_reused_l"], wb["fresh_water_l"]],
                               hole=0.6, marker=dict(colors=[GREEN, BLUE]), sort=False, textinfo="none"))
        fig.update_layout(height=200, margin=dict(l=0, r=0, t=10, b=0), showlegend=True,
                          annotations=[dict(text=f"{wb['greywater_share_pct']:.0f}%<br>greywater", showarrow=False)])
        st.plotly_chart(fig, width="stretch")
        st.caption(f"UV lamp was on for {ctl['uv_on_while_refilling_pct']}% of greywater refills (interlock). "
                   f"Nutrient doses: {ctl['nutrient_doses']}, pH-down doses: {ctl['ph_down_doses']}.")

with tab3:
    fig = make_subplots(rows=2, cols=1, shared_xaxes=True, vertical_spacing=0.08,
                        subplot_titles=("Temperature (°C) and humidity (%)", "Light (lux) and grow light"),
                        specs=[[{"secondary_y": True}], [{"secondary_y": True}]])
    fig.add_trace(go.Scattergl(x=x, y=df["air_temp_c"], name="Air temp", line=dict(color=RED, width=1)), row=1, col=1)
    fig.add_trace(go.Scattergl(x=x, y=df["water_temp_c"], name="Water temp", line=dict(color=BLUE, width=1.5)), row=1, col=1)
    fig.add_trace(go.Scattergl(x=x, y=df["humidity_pct"], name="Humidity", line=dict(color=GREY, width=1)),
                  row=1, col=1, secondary_y=True)
    fig.add_trace(go.Scattergl(x=x, y=df["lux"], name="Daylight", line=dict(color=ORANGE, width=1)), row=2, col=1)
    fig.add_trace(go.Scattergl(x=x, y=df["grow_light"], name="Grow light on", fill="tozeroy",
                               line=dict(color=GREEN, width=0.5)), row=2, col=1, secondary_y=True)
    fig.update_yaxes(range=[0, 4], showticklabels=False, row=2, col=1, secondary_y=True)
    fig.update_layout(height=560, margin=dict(l=10, r=10, t=40, b=10), legend=dict(orientation="h", y=-0.08))
    st.plotly_chart(fig, width="stretch")

with tab4:
    if faults:
        s = score(flags["any"], df["fault"])
        c = st.columns(3)
        c[0].metric("Recall (faulty samples caught)", f"{100 * s['recall']:.0f}%")
        c[1].metric("Precision", f"{100 * s['precision']:.0f}%")
        c[2].metric("False alarms", s["false_alarms"])
        st.dataframe(pd.DataFrame([{"Injected fault": k.replace("_", " "), "Share flagged": f"{100 * v:.0f}%"}
                                   for k, v in s["share_of_each_fault_flagged"].items()]),
                     hide_index=True, width="content")
    flagged = df[flags["any"]].assign(reason=flags.loc[flags["any"], "reason"])
    st.subheader(f"Flagged samples ({len(flagged)})")
    st.dataframe(flagged[["timestamp", "reason", "fault", "ph", "tds_ppm", "level_pct", "air_temp_c", "alarms"]],
                 hide_index=True, width="stretch", height=320)
    st.caption("Detectors: missing values, robust z-score spikes, flatlines (a frozen sensor), and pH level "
               "shifts larger than any dose could cause. See hydro/anomaly.py.")
