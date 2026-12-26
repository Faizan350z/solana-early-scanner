"""Price/flow metrics from already-fetched trade rows; no additional market calls."""
from datetime import datetime, timezone
from math import isfinite
from statistics import median


def positive(value):
    try:
        x=float(value)
        return x if isfinite(x) and x>0 else None
    except (TypeError,ValueError,OverflowError):
        return None


def summarize(rows, mint, now=None):
    now = now or datetime.now(timezone.utc)
    end = now.timestamp()
    prices, trades, seen = {}, [], set()
    for row in rows[:300]:
        if not isinstance(row,dict) or not isinstance(row.get("attributes"),dict):
            continue
        a=row["attributes"]
        if a.get("is_anomalous") is True:
            continue
        try:
            stamp=datetime.fromisoformat(a["block_timestamp"].replace("Z","+00:00"))
            if stamp.tzinfo is None:
                continue
            t=stamp.timestamp()
        except (KeyError,TypeError,ValueError,AttributeError):
            continue
        if not end-75<=t<=end:
            continue
        f,to=a.get("from_token_address"),a.get("to_token_address")
        if f==mint and to and to!=mint:
            side,price="sell",positive(a.get("price_from_in_usd"))
        elif to==mint and f and f!=mint:
            side,price="buy",positive(a.get("price_to_in_usd"))
        else:
            continue
        key=row.get("id") or (a.get("tx_hash"),t,side,str(a.get("volume_in_usd")))
        if not isinstance(key,(str,tuple)) or key in seen:
            continue
        seen.add(key)
        if price:
            prices.setdefault(t,[]).append(price)
        usd=positive(a.get("volume_in_usd"))
        if usd:
            trades.append((t,side,usd))
    points=sorted((t,median(v)) for t,v in prices.items())
    latest=points[-1] if points else None
    fresh=bool(latest and end-latest[0]<=10)
    result={"rows":len(trades),"price_points":len(points),"sample_time":end,
            "latest_age_seconds":end-latest[0] if latest else None,"windows":{}}
    if len(points)>=2:
        result["observed_change_pct"]=(latest[1]/points[0][1]-1)*100
        result["observed_span_seconds"]=latest[0]-points[0][0]
    else:
        result["observed_change_pct"]=None
        result["observed_span_seconds"]=None
    for seconds in (15,30,60):
        boundary=end-seconds
        # No interpolation or extrapolation: require a point around the actual boundary.
        base=next((p for p in reversed(points) if boundary-10<=p[0]<=boundary),None)
        span_ok=fresh and base is not None and latest[0]>base[0]
        samples=[p for p in points if boundary<=p[0]<=end]
        # Flow must span the window; even then it is a sample, not whole market activity.
        covered=bool(trades and min(t for t,_,_ in trades)<=boundary and max(t for t,_,_ in trades)>=end-10)
        result["windows"][str(seconds)]={"change_pct":(latest[1]/base[1]-1)*100 if span_ok else None,
            "observed_span_seconds":latest[0]-base[0] if span_ok else None,
            "buy_usd":sum(v for t,s,v in trades if t>=boundary and s=="buy") if covered else None,
            "sell_usd":sum(v for t,s,v in trades if t>=boundary and s=="sell") if covered else None,
            "drawdown_pct":(latest[1]/max(p[1] for p in samples)-1)*100 if span_ok and samples else None,
            "extension_pct":(latest[1]/min(p[1] for p in samples)-1)*100 if span_ok and samples else None}
    return result


def format_summary(result):
    if not result:
        return "Momentum: unavailable (no sampled trade data)"
    windows=result["windows"]
    def pct(x):
        return "?" if x is None else f"{x:+.1f}%"
    p=[pct(windows[str(s)]["change_pct"]) for s in (15,30,60)]
    sixty=windows["60"]
    buy,sell=sixty["buy_usd"],sixty["sell_usd"]
    change30,change60=windows["30"]["change_pct"],sixty["change_pct"]
    dd=sixty["drawdown_pct"]
    flags=[]
    if (change30 is not None and change30>=30) or (change60 is not None and change60>=60):
        flags.append("rapid rise")
    if dd is not None and dd<=-10:
        flags.append("peak reversal")
    risk = ", ".join(flags) if flags else ("no threshold crossed" if change30 is not None and change60 is not None and dd is not None else "unknown")
    flow="unknown" if buy is None or sell is None else f"${buy:,.0f}/${sell:,.0f}"
    age=result.get("latest_age_seconds")
    observed=result.get("observed_change_pct")
    span=result.get("observed_span_seconds")
    if age is None:
        diagnostic="No usable token USD price points"
    elif age>10:
        diagnostic=f"Last price {age:.0f}s old; fixed windows stale"
    elif any(v["change_pct"] is None for v in windows.values()):
        diagnostic=f"Only {result['price_points']} price points; missing window baseline"
    else:
        diagnostic=f"Last price {age:.0f}s old"
    if observed is not None and span is not None:
        diagnostic+=f" | observed {observed:+.1f}% over {span:.0f}s (not fixed-window momentum)"
    return ("Approx. momentum 15/30/60s: "+ " / ".join(p)+
            f" | 60s peak drawdown {pct(sixty['drawdown_pct'])}\n"
            f"Sampled low extension {pct(sixty['extension_pct'])} | Experimental flags: {risk}\n"
            f"60s sampled buys/sells: {flow} | ? = insufficient data; not an exit quote\n"+diagnostic)
