import argparse
from datetime import datetime, timezone
from pathlib import Path

from database import connect_db, ensure_schema


DB_FILE = "onions.db"


def percentage(part, whole):
    return (part / whole * 100) if whole else 0.0


# Every tracked service with its newest completed-cycle result and one of five
# mutually exclusive states. SQLite fills p.status from the MAX(started_at) row.
SERVICES_SQL = """
    SELECT u.url, u.first_seen, u.last_alive, u.total_pings, u.alive_pings,
           CASE
               WHEN latest.status IS NULL THEN 'unchecked'
               WHEN latest.status = 'alive' AND u.alive_pings = u.total_pings THEN 'steady'
               WHEN latest.status = 'alive' THEN 'intermittent'
               WHEN u.alive_pings > 0 THEN 'lost'
               ELSE 'never'
           END AS state
    FROM urls u
    LEFT JOIN (
        SELECT p.url, p.status, MAX(c.started_at)
        FROM pings p JOIN cycles c ON c.cycle_id = p.cycle_id
        WHERE c.status = 'completed'
        GROUP BY p.url
    ) latest ON latest.url = u.url
"""
STATES = ("steady", "intermittent", "lost", "never", "unchecked")


def summarize(connection):
    """Headline numbers, shared by the terminal report and the dashboard."""
    states = dict.fromkeys(STATES, 0)
    states.update(
        connection.execute(f"SELECT state, COUNT(*) FROM ({SERVICES_SQL}) GROUP BY state")
        .fetchall()
    )
    cycles = {"completed": 0, "aborted": 0}
    cycles.update(
        connection.execute("SELECT status, COUNT(*) FROM cycles GROUP BY status").fetchall()
    )
    # Was alive in one cycle and dead in a later one, whatever happened since.
    churned = connection.execute(
        """
        SELECT COUNT(*) FROM (
            SELECT p.url
            FROM pings p JOIN cycles c ON c.cycle_id = p.cycle_id
            WHERE c.status = 'completed'
            GROUP BY p.url
            HAVING MIN(CASE WHEN p.status = 'alive' THEN c.started_at END)
                 < MAX(CASE WHEN p.status = 'dead' THEN c.started_at END)
        )
        """
    ).fetchone()[0]
    return {
        "total": sum(states.values()),
        "states": states,
        "current_alive": states["steady"] + states["intermittent"],
        "ever_alive": states["steady"] + states["intermittent"] + states["lost"],
        "churned": churned,
        "completed_cycles": cycles["completed"],
        "aborted_cycles": cycles["aborted"],
    }


def cycle_history(connection):
    """All cycles in time order; completed ones carry their churn.

    died/returned compare each service with its previous completed check.
    """
    return [
        dict(row)
        for row in connection.execute(
            """
            SELECT c.cycle_id, c.started_at, c.ended_at, c.total, c.alive, c.status,
                   COALESCE(t.died, 0) AS died, COALESCE(t.returned, 0) AS returned
            FROM cycles c
            LEFT JOIN (
                SELECT cycle_id,
                       SUM(previous = 'alive' AND status = 'dead') AS died,
                       SUM(previous = 'dead' AND status = 'alive') AS returned
                FROM (
                    SELECT p.cycle_id, p.status,
                           LAG(p.status) OVER (
                               PARTITION BY p.url ORDER BY c.started_at, c.cycle_id
                           ) AS previous
                    FROM pings p JOIN cycles c ON c.cycle_id = p.cycle_id
                    WHERE c.status = 'completed'
                )
                GROUP BY cycle_id
            ) t ON t.cycle_id = c.cycle_id
            ORDER BY datetime(c.started_at), c.cycle_id
            """
        )
    ]


def lifespans(connection):
    """Observed alive spans in hours. All are lower bounds, never lifespans."""
    # MAX - MIN across alive observations only proves the service was up across
    # that span, so it is a lower bound, never a lifespan. A URL seen alive in a
    # single cycle contributes 0 hours: it was up at one instant, not for zero
    # time. Reported as a bound, with the two groups that make it a bound.
    row = connection.execute(
        """
        SELECT COUNT(*) AS observed,
               AVG(hours_alive) AS mean_hours,
               MAX(hours_alive) AS max_hours,
               SUM(single_observation) AS single
        FROM (
            SELECT (julianday(MAX(p.timestamp)) - julianday(MIN(p.timestamp))) * 24 AS hours_alive,
                   COUNT(*) = 1 AS single_observation
            FROM pings p JOIN cycles c ON c.cycle_id = p.cycle_id
            WHERE c.status = 'completed' AND p.status = 'alive'
            GROUP BY p.url
        )
        """
    ).fetchone()
    return {
        "observed": row["observed"],
        "mean_hours": row["mean_hours"] or 0,
        "max_hours": row["max_hours"] or 0,
        "single": row["single"] or 0,
    }


def report_text(connection):
    stats = summarize(connection)
    span = lifespans(connection)
    total = stats["total"]
    ever_alive = stats["ever_alive"]
    never_alive = total - ever_alive
    always_alive = stats["states"]["steady"]
    churned = stats["churned"]
    # Right-censored: alive when we last looked, so the true lifespan runs past
    # the end of the observation window by an unknown amount.
    censored = stats["current_alive"]
    lines = []
    add = lines.append

    add("=== ONION SERVICE CHURN REPORT ===")
    add(f"Generated: {datetime.now(timezone.utc).isoformat()}")
    add(f"Completed cycles:          {stats['completed_cycles']}")
    add(f"Aborted cycles/gaps:       {stats['aborted_cycles']}")
    add("")
    add(f"Total URLs discovered:     {total}")
    add(f"Ever seen alive:           {ever_alive} ({percentage(ever_alive, total):.1f}%)")
    add(f"Never responded:           {never_alive} ({percentage(never_alive, total):.1f}%)")
    add(f"Consistently alive:        {always_alive} ({percentage(always_alive, total):.1f}%)")
    add(f"Churned (alive then dead): {churned} ({percentage(churned, total):.1f}%)")
    add(
        f"Mean observed alive span:  >={span['mean_hours']:.1f} hours "
        f"(LOWER BOUND, n={span['observed']})"
    )
    add(f"Longest observed span:     >={span['max_hours']:.1f} hours (LOWER BOUND)")
    add(f"Single-observation URLs:   {span['single']} (alive in one cycle; span >=0h)")
    add(f"Right-censored URLs:       {censored} (still alive in latest completed cycle)")
    add("  Spans are lower bounds: observation starts after a service exists and")
    add("  ends while it may still be running. No survival model is applied.")

    add("\nPer-cycle breakdown:")
    cycles = cycle_history(connection)
    if not cycles:
        add("  No cycles recorded.")
    for cycle in cycles:
        if cycle["status"] == "aborted":
            add(f"  {cycle['started_at']} — GAP (cycle {cycle['cycle_id']} aborted)")
        else:
            add(
                f"  {cycle['started_at']} — {cycle['alive']}/{cycle['total']} alive "
                f"({percentage(cycle['alive'], cycle['total']):.1f}%), "
                f"{cycle['died']} died, {cycle['returned']} returned"
            )
    return "\n".join(lines)


def report(db_path=DB_FILE):
    connection = connect_db(db_path)
    ensure_schema(connection)
    print("\n" + report_text(connection))
    connection.close()


def main():
    parser = argparse.ArgumentParser(description="Print onion churn statistics")
    parser.add_argument("--db", type=Path, default=Path(DB_FILE))
    args = parser.parse_args()
    if not args.db.exists():
        raise SystemExit(f"Database not found: {args.db}")
    report(args.db)


if __name__ == "__main__":
    main()
