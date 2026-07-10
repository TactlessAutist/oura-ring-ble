"""
Oura Ring 4 Live Dashboard

Connects to the ring, syncs all stored sensor data, and generates
a beautiful interactive HTML dashboard that auto-opens in the browser.

Usage:
    PYTHONPATH=src python scripts/dashboard.py
    PYTHONPATH=src python scripts/dashboard.py --live   # also trigger a live HR session first
"""
from __future__ import annotations

import argparse
import asyncio
import os
import sys
import webbrowser
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import plotly.graph_objects as go
from plotly.subplots import make_subplots

from oura_ring_ble import (
    FeatureId,
    FeatureMode,
    OuraRing,
    SensorData,
)


def build_dashboard(data: SensorData, ring: OuraRing) -> go.Figure:
    """Build the full plotly dashboard from synced sensor data."""

    # Count what we have
    has_temp = len(data.temperature) > 0
    has_hr = len(data.heart_rate) > 0
    has_spo2 = len(data.spo2) > 0
    has_motion = len(data.motion) > 0
    has_states = len(data.state_changes) > 0

    # Determine subplot layout
    rows = sum([has_temp, has_hr, has_spo2, has_motion]) or 1
    titles = []
    if has_temp:
        titles.append("Temperature (°C)")
    if has_hr:
        titles.append("Heart Rate (BPM)")
    if has_spo2:
        titles.append("SpO2 Readings")
    if has_motion:
        titles.append("Motion Intensity")
    if not titles:
        titles.append("No sensor data")

    fig = make_subplots(
        rows=rows,
        cols=1,
        subplot_titles=titles,
        vertical_spacing=0.08,
        shared_xaxes=True,
    )

    row = 1

    # --- Temperature ---
    if has_temp:
        times = [t.wall_time for t in data.temperature if t.wall_time]
        finger = [t.finger_c for t in data.temperature if t.wall_time]
        core = [t.core_estimate_c for t in data.temperature if t.wall_time]
        distal = [t.distal_c for t in data.temperature if t.wall_time]

        fig.add_trace(
            go.Scatter(
                x=times,
                y=finger,
                mode="lines+markers",
                name="Finger",
                line=dict(color="#FF6B6B", width=2),
                marker=dict(size=5),
                hovertemplate="%{y:.1f}°C<br>%{x|%H:%M:%S}<extra>Finger</extra>",
            ),
            row=row,
            col=1,
        )
        fig.add_trace(
            go.Scatter(
                x=times,
                y=core,
                mode="lines+markers",
                name="Core Est.",
                line=dict(color="#FF4444", width=3),
                marker=dict(size=5),
                hovertemplate="%{y:.1f}°C<br>%{x|%H:%M:%S}<extra>Core Est.</extra>",
            ),
            row=row,
            col=1,
        )
        fig.add_trace(
            go.Scatter(
                x=times,
                y=distal,
                mode="lines+markers",
                name="Distal",
                line=dict(color="#FFB366", width=2, dash="dot"),
                marker=dict(size=4),
                hovertemplate="%{y:.1f}°C<br>%{x|%H:%M:%S}<extra>Distal</extra>",
            ),
            row=row,
            col=1,
        )
        fig.update_yaxes(title_text="°C", row=row, col=1)
        row += 1

    # --- Heart Rate ---
    if has_hr:
        hr_times = [h.wall_time for h in data.heart_rate if h.wall_time and h.average_hr]
        hr_avg = [h.average_hr for h in data.heart_rate if h.wall_time and h.average_hr]

        # Color by HR zone
        colors = []
        for hr in hr_avg:
            if hr < 60:
                colors.append("#4ECDC4")  # low/resting
            elif hr < 80:
                colors.append("#45B7D1")  # normal
            elif hr < 100:
                colors.append("#FFA07A")  # elevated
            else:
                colors.append("#FF6B6B")  # high

        fig.add_trace(
            go.Scatter(
                x=hr_times,
                y=hr_avg,
                mode="lines+markers",
                name="Heart Rate",
                line=dict(color="#FF6B6B", width=2),
                marker=dict(size=6, color=colors, line=dict(width=1, color="white")),
                hovertemplate="%{y:.0f} bpm<br>%{x|%H:%M:%S}<extra>HR</extra>",
                fill="tozeroy",
                fillcolor="rgba(255, 107, 107, 0.1)",
            ),
            row=row,
            col=1,
        )

        # Add average line
        if hr_avg:
            avg_hr = sum(hr_avg) / len(hr_avg)
            fig.add_hline(
                y=avg_hr,
                line_dash="dash",
                line_color="rgba(255,107,107,0.5)",
                annotation_text=f"avg: {avg_hr:.0f} bpm",
                annotation_position="top right",
                row=row,
                col=1,
            )

        fig.update_yaxes(title_text="BPM", row=row, col=1)
        row += 1

    # --- SpO2 ---
    if has_spo2:
        spo2_times = [s.wall_time for s in data.spo2 if s.wall_time and s.values]
        # Take average of values in each reading
        spo2_avgs = []
        for s in data.spo2:
            if s.wall_time and s.values:
                vals = [v for v in s.values if 50 < v < 110]  # filter reasonable range
                if vals:
                    spo2_avgs.append(sum(vals) / len(vals))
                else:
                    spo2_times = spo2_times[:-1] if spo2_times else spo2_times

        if spo2_avgs and len(spo2_times) == len(spo2_avgs):
            fig.add_trace(
                go.Scatter(
                    x=spo2_times,
                    y=spo2_avgs,
                    mode="lines+markers",
                    name="SpO2",
                    line=dict(color="#4ECDC4", width=2),
                    marker=dict(size=5),
                    hovertemplate="%{y:.0f}<br>%{x|%H:%M:%S}<extra>SpO2</extra>",
                ),
                row=row,
                col=1,
            )
        fig.update_yaxes(title_text="Raw Value", row=row, col=1)
        row += 1

    # --- Motion ---
    if has_motion:
        motion_times = [m.wall_time for m in data.motion if m.wall_time]
        intensity = []
        for m in data.motion:
            if m.wall_time:
                i = m.raw.get("intensity", 0)
                intensity.append(i)

        fig.add_trace(
            go.Bar(
                x=motion_times,
                y=intensity,
                name="Motion",
                marker_color="rgba(69, 183, 209, 0.7)",
                hovertemplate="Intensity: %{y}<br>%{x|%H:%M:%S}<extra>Motion</extra>",
            ),
            row=row,
            col=1,
        )
        fig.update_yaxes(title_text="Intensity", row=row, col=1)
        row += 1

    # --- Layout ---
    battery = ring.info.battery.battery_level if ring.info.battery else "?"
    serial = ring.info.serial_number or "?"
    fw = str(ring.info.firmware.firmware_version) if ring.info.firmware else "?"
    hw = ring.info.hardware_id or "?"

    info_text = (
        f"Serial: {serial} | Hardware: {hw} | "
        f"Firmware: {fw} | Battery: {battery}%"
    )
    summary = data.summary
    stats_text = (
        f"Events: {summary['total_events']} | "
        f"Temp: {summary['temperature_readings']} readings | "
        f"HR: {summary['heart_rate_readings']} readings | "
        f"SpO2: {summary['spo2_readings']} readings | "
        f"Motion: {summary['motion_readings']} readings"
    )

    fig.update_layout(
        title=dict(
            text=(
                f"<b>Oura Ring 4 Dashboard</b><br>"
                f"<span style='font-size:12px; color:#888'>{info_text}</span><br>"
                f"<span style='font-size:11px; color:#aaa'>{stats_text}</span>"
            ),
            x=0.5,
            xanchor="center",
        ),
        template="plotly_dark",
        height=350 * rows + 120,
        showlegend=True,
        legend=dict(
            orientation="h",
            yanchor="bottom",
            y=1.02,
            xanchor="right",
            x=1,
        ),
        font=dict(family="Inter, -apple-system, sans-serif"),
        hovermode="x unified",
        margin=dict(t=140, b=40),
    )

    # Style x-axes
    for i in range(1, rows + 1):
        fig.update_xaxes(
            showgrid=True,
            gridcolor="rgba(255,255,255,0.05)",
            row=i,
            col=1,
        )
        fig.update_yaxes(
            showgrid=True,
            gridcolor="rgba(255,255,255,0.05)",
            row=i,
            col=1,
        )

    # Bottom x-axis label
    fig.update_xaxes(title_text="Time", row=rows, col=1)

    return fig


def build_state_timeline(data: SensorData) -> go.Figure | None:
    """Build a timeline of state changes and debug events."""
    if not data.state_changes:
        return None

    times = [s.wall_time for s in data.state_changes if s.wall_time]
    labels = [s.description for s in data.state_changes if s.wall_time]
    codes = [s.state_code for s in data.state_changes if s.wall_time]

    if not times:
        return None

    colors = {1: "#FF6B6B", 2: "#4ECDC4", 3: "#FFB366", 5: "#45B7D1"}

    fig = go.Figure()
    fig.add_trace(
        go.Scatter(
            x=times,
            y=codes,
            mode="markers+text",
            text=labels,
            textposition="top center",
            marker=dict(
                size=12,
                color=[colors.get(c, "#888") for c in codes],
                line=dict(width=1, color="white"),
            ),
            hovertemplate="%{text}<br>State: %{y}<br>%{x|%H:%M:%S}<extra></extra>",
        )
    )

    fig.update_layout(
        title="<b>Ring State Timeline</b>",
        template="plotly_dark",
        height=300,
        showlegend=False,
        yaxis_title="State Code",
        xaxis_title="Time",
        font=dict(family="Inter, -apple-system, sans-serif"),
        margin=dict(t=60, b=40),
    )
    return fig


async def run_dashboard(args: argparse.Namespace) -> None:
    print("=" * 50)
    print("  Oura Ring 4 Dashboard")
    print("=" * 50)
    print()

    ring = OuraRing(scan_timeout=90.0)

    async def do_connect(retries: int = 3):
        for attempt in range(retries):
            try:
                await ring.connect()
                await ring.authenticate()
                await ring.sync_time()
                await ring.read_device_info()
                return
            except Exception as e:
                print(f"  Connection attempt {attempt+1} failed: {e}")
                try:
                    await ring.disconnect()
                except Exception:
                    pass
                ring._client = None
                if attempt < retries - 1:
                    print("  Retrying in 3s...")
                    await asyncio.sleep(3)
        raise RuntimeError("Could not connect after retries")

    await do_connect()

    try:
        # Optionally trigger a live HR session
        if args.live:
            print("\nStarting live HR measurement session...")
            await ring.enable_feature(FeatureId.DAYTIME_HR, FeatureMode.REQUESTED)
            await ring.enable_feature(FeatureId.SPO2, FeatureMode.REQUESTED)
            await ring.subscribe_feature(FeatureId.DAYTIME_HR)
            print("  Sensors activated. Waiting 65s for measurement...")
            # Keep connection alive by polling during the wait
            for i in range(13):
                await asyncio.sleep(5)
                try:
                    await ring.get_battery_level()
                except Exception:
                    pass
                if (i + 1) % 3 == 0:
                    print(f"  ...{(i+1)*5}s")
            print("  Measurement window complete.")

            # Reconnect if the connection dropped - ring needs time to wake back up
            if not ring.is_connected:
                print("  Connection dropped. Waiting for ring to restart advertising...")
                ring._client = None
                ring._scan_timeout = 90.0  # give it much longer to wake up
                for retry in range(5):
                    try:
                        await asyncio.sleep(5)
                        await do_connect(retries=1)
                        break
                    except Exception:
                        print(f"  Reconnect attempt {retry+1}/5...")
                ring._scan_timeout = 30.0

        # Sync all data
        print("\nSyncing sensor data from ring...")
        data = await ring.sync_sensor_data()

        print(f"\nBuilding dashboard...")
        print(f"  {data.summary}")

        # Build main dashboard
        fig = build_dashboard(data, ring)

        # Build state timeline
        timeline = build_state_timeline(data)

        # Combine into HTML
        outpath = Path("oura_dashboard.html")

        main_html = fig.to_html(full_html=False, include_plotlyjs="cdn")
        timeline_html = (
            timeline.to_html(full_html=False, include_plotlyjs=False)
            if timeline
            else ""
        )

        html = f"""<!DOCTYPE html>
<html>
<head>
    <title>Oura Ring 4 Dashboard</title>
    <meta charset="utf-8">
    <style>
        body {{
            background: #111;
            color: #eee;
            font-family: Inter, -apple-system, BlinkMacSystemFont, sans-serif;
            margin: 0;
            padding: 20px;
        }}
        .container {{
            max-width: 1200px;
            margin: 0 auto;
        }}
        .card {{
            background: #1a1a2e;
            border-radius: 16px;
            padding: 20px;
            margin-bottom: 20px;
            box-shadow: 0 4px 20px rgba(0,0,0,0.3);
        }}
        .stats-grid {{
            display: grid;
            grid-template-columns: repeat(auto-fit, minmax(180px, 1fr));
            gap: 16px;
            margin-bottom: 20px;
        }}
        .stat-card {{
            background: linear-gradient(135deg, #16213e, #1a1a2e);
            border-radius: 12px;
            padding: 20px;
            text-align: center;
            border: 1px solid rgba(255,255,255,0.05);
        }}
        .stat-value {{
            font-size: 2.5em;
            font-weight: 700;
            background: linear-gradient(135deg, #FF6B6B, #4ECDC4);
            -webkit-background-clip: text;
            -webkit-text-fill-color: transparent;
        }}
        .stat-label {{
            font-size: 0.85em;
            color: #888;
            margin-top: 4px;
        }}
        .header {{
            text-align: center;
            padding: 20px 0;
        }}
        .header h1 {{
            font-size: 2em;
            margin: 0;
            background: linear-gradient(135deg, #FF6B6B, #4ECDC4);
            -webkit-background-clip: text;
            -webkit-text-fill-color: transparent;
        }}
        .header p {{
            color: #666;
            font-size: 0.9em;
        }}
        .footer {{
            text-align: center;
            color: #444;
            font-size: 0.8em;
            padding: 20px;
        }}
    </style>
</head>
<body>
    <div class="container">
        <div class="header">
            <h1>Oura Ring 4</h1>
            <p>Generated {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}</p>
        </div>

        <div class="stats-grid">
            <div class="stat-card">
                <div class="stat-value">{data.summary.get('latest_temp_finger_c', '?'):.1f}°</div>
                <div class="stat-label">Finger Temp (°C)</div>
            </div>
            <div class="stat-card">
                <div class="stat-value">{data.summary.get('latest_temp_core_c', '?'):.1f}°</div>
                <div class="stat-label">Core Temp Est (°C)</div>
            </div>
            <div class="stat-card">
                <div class="stat-value">{data.summary.get('latest_hr_bpm', '?')}</div>
                <div class="stat-label">Last HR (BPM)</div>
            </div>
            <div class="stat-card">
                <div class="stat-value">{ring.info.battery.battery_level if ring.info.battery else '?'}%</div>
                <div class="stat-label">Battery</div>
            </div>
            <div class="stat-card">
                <div class="stat-value">{data.summary['total_events']}</div>
                <div class="stat-label">Total Events</div>
            </div>
            <div class="stat-card">
                <div class="stat-value">{data.summary['temperature_readings']}</div>
                <div class="stat-label">Temp Readings</div>
            </div>
        </div>

        <div class="card">
            {main_html}
        </div>

        {"<div class='card'>" + timeline_html + "</div>" if timeline_html else ""}

        <div class="footer">
            Serial: {ring.info.serial_number or '?'} |
            Firmware: {str(ring.info.firmware.firmware_version) if ring.info.firmware else '?'} |
            Hardware: {ring.info.hardware_id or '?'}
        </div>
    </div>
</body>
</html>"""

        outpath.write_text(html)
        print(f"\nDashboard saved to {outpath.resolve()}")
        print("Opening in browser...")
        webbrowser.open(f"file://{outpath.resolve()}")
    finally:
        await ring.disconnect()


def main():
    parser = argparse.ArgumentParser(description="Oura Ring 4 Dashboard")
    parser.add_argument(
        "--live",
        action="store_true",
        help="Trigger a live HR/SpO2 measurement session before syncing",
    )
    args = parser.parse_args()
    asyncio.run(run_dashboard(args))


if __name__ == "__main__":
    main()
