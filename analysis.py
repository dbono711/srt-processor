import numpy as np
import pandas as pd

from typing import List

# srt-live-transmit runs with -fullstats, so these counters are session totals
_COUNTERS = ["pktRecv", "pktRcvLoss", "pktRcvDrop", "pktRcvRetrans"]
_GAUGES = [
    "msRTT",
    "jitter",
    "mbpsBandwidth",
    "mbpsRecvRate",
    "byteAvailRcvBuf",
    "msRcvBuf",
    "msRcvTsbPdDelay",
]
_DOC_SECTIONS = [
    "pktRecvTotal",
    "pktRcvLossTotal",
    "pktRcvDropTotal",
    "pktRcvRetransTotal",
    "mbpsRecvRate",
    "msRTT",
    "mbpsBandwidth",
    "byteAvailRcvBuf",
    "msRcvBuf",
    "msRcvTsbPdDelay",
]


def downsample(data: pd.DataFrame, columns: List[str], max_rows: int = 2000) -> pd.DataFrame:
    """Reduce rows for plotting while keeping each column's local extremes.

    Splits the rows into equal buckets and keeps the rows holding the minimum
    and maximum of every column in each bucket, so short spikes survive.

    Args:
        data (pd.DataFrame): Data to reduce, without missing values in columns.
        columns (List[str]): Plotted columns whose extremes must be kept.
        max_rows (int): Approximate row limit; smaller data is returned as is.

    Returns:
        pd.DataFrame: The original data, or a subset of its rows in order.
    """
    if len(data) <= max_rows:
        return data

    data = data.reset_index(drop=True)
    bucket_count = max_rows // (2 * len(columns))
    buckets = data.groupby(np.arange(len(data)) * bucket_count // len(data))[columns]
    keep = np.concatenate(
        [[0, len(data) - 1], buckets.idxmin().to_numpy().ravel(), buckets.idxmax().to_numpy().ravel()]
    )
    return data.loc[np.unique(keep)]


def summarize_session(data: pd.DataFrame, buckets: int = 30, worst: int = 10) -> str:
    """Condense session statistics into a bounded-size text summary for the LLM.

    Args:
        data (pd.DataFrame): The processed statistics data.
        buckets (int): Maximum number of time buckets in the trend table.
        worst (int): Number of worst intervals to include per metric.

    Returns:
        str: Markdown headings with CSV tables of totals, statistics, trends and anomalies.
    """
    rows = data[_GAUGES].copy()
    rows.insert(0, "seconds", data["Time"] / 1000)

    # Convert running totals to per-interval counts
    for counter in _COUNTERS:
        rows[counter] = data[counter].diff().fillna(data[counter])

    totals = data[_COUNTERS].iloc[-1]
    statistics = rows[_GAUGES].agg(["min", "mean", "max"]).T
    statistics.insert(2, "p95", rows[_GAUGES].quantile(0.95))

    grouped = rows.groupby(pd.cut(rows["seconds"], bins=min(buckets, len(rows))), observed=False)
    trend = grouped.agg(
        samples=("seconds", "size"),
        msRTT_mean=("msRTT", "mean"),
        msRTT_max=("msRTT", "max"),
        jitter_max=("jitter", "max"),
        mbpsRecvRate_mean=("mbpsRecvRate", "mean"),
        byteAvailRcvBuf_min=("byteAvailRcvBuf", "min"),
        msRcvBuf_mean=("msRcvBuf", "mean"),
        **{counter: (counter, "sum") for counter in _COUNTERS},
    )
    trend.index = [f"{interval.right:.1f}" for interval in trend.index]

    anomalies = [rows.nlargest(worst, "msRTT")]
    for counter in ["pktRcvLoss", "pktRcvDrop"]:
        anomalies.append(rows[rows[counter] > 0].nlargest(worst, counter))
    anomaly_rows = rows.loc[pd.concat(anomalies).index.unique().sort_values()]

    return "\n\n".join(
        [
            f"## Session\nDuration: {rows['seconds'].iloc[-1]:.1f}s, samples: {len(rows)}",
            f"## Packet totals\n{totals.to_csv(header=False)}",
            f"## Metric statistics\n{statistics.to_csv(float_format='%.3f', index_label='metric')}",
            f"## Trend by time bucket\n{trend.to_csv(float_format='%.3f', index_label='bucket_end_seconds')}",
            f"## Worst intervals\n{anomaly_rows.to_csv(float_format='%.3f', index=False)}",
        ]
    )


def extract_metric_docs(statistics_doc: str) -> str:
    """Return only the statistics.md sections for metrics sent to the LLM.

    Args:
        statistics_doc (str): Full contents of statistics.md.

    Returns:
        str: The matching sections, using the first (socket-level) match of each.
    """
    sections = {}
    name = None
    for line in statistics_doc.splitlines():
        if line.startswith("#"):
            heading = line.lstrip("#").strip()
            name = heading if heading in _DOC_SECTIONS and heading not in sections else None
            if name:
                sections[name] = []
        if name:
            sections[name].append(line)

    return "\n".join("\n".join(lines) for lines in sections.values())
