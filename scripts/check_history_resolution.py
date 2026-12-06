"""Regression checks for the chart endpoint using isolated sensor files."""
import csv
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import vmc_server as server


class Clock(datetime):
    @classmethod
    def now(cls):
        return cls(2026, 11, 1, 12, 30, tzinfo=timezone.utc)


def check():
    now = Clock.now()
    with tempfile.TemporaryDirectory() as tmp, patch.object(server, "DATA_DIR", tmp), patch.object(server, "datetime", Clock):
        server.ensure_data_directory()
        client = server.app.test_client()

        def history(hours):
            response = client.get("/api/chart-history", query_string={"hours": hours})
            assert response.status_code == 200
            return response.get_json()

        def append(sensor_id, rows):
            with open(Path(tmp) / f"sensor{sensor_id}.csv", "a", newline="") as output:
                writer = csv.writer(output)
                for i, (stamp, temperature, humidity) in enumerate(rows):
                    writer.writerow([stamp.isoformat(), i, temperature, humidity, 3900, -52])

        assert history("all")["sensors"] == []
        for invalid in ("0", "-1", "bad", "inf", "nan"):
            assert client.get("/api/chart-history", query_string={"hours": invalid}).status_code == 400

        append(1, [(now - timedelta(seconds=i * 6), 12 + i, 50) for i in range(60)])
        result = history(1)
        points = result["sensors"][0]["points"]
        assert result["periodSeconds"] == 0 and len(points) == 60
        assert points == sorted(points) and points[-1] == [int(now.timestamp() * 1000), 12, 50]

        append(2, [(now - timedelta(seconds=i), 20, 45) for i in range(3601)])
        # These samples share a day but represent different counts in the hourly cache.
        old = now - timedelta(days=2)
        append(3, [(old, 10, 30)] * 6 + [(old + timedelta(hours=1), 24, 58)])
        append(4, [(now - timedelta(days=i), 20, 50) for i in range(35, 3650)])
        for hours in (1, 12, 24, 168, 720, "all"):
            data = history(hours)
            for sensor in data["sensors"]:
                rows = sensor["points"]
                assert 0 < len(rows) <= server.CHART_POINT_LIMIT
                assert rows == sorted(rows) and all(len(row) == 3 for row in rows)
                if hours != "all":
                    assert rows[0][0] >= (now - timedelta(hours=hours)).timestamp() * 1000
        assert history(1)["spanHours"] > 9 * 8760
        assert history(168)["periodSeconds"] == 3600
        long_view = history("all")
        weighted = next(s for s in long_view["sensors"] if s["name"] == server.SENSORS[3]["name"])
        assert len(weighted["points"]) == 1 and weighted["points"][0][1:] == [12, 34]
        old = now - timedelta(days=500)
        window = {"start": int(old.timestamp() * 1000), "end": int(old.timestamp() * 1000) + 600000}
        def zoom():
            return client.get("/api/chart-history", query_string=window).get_json()
        zoom()
        append(1, [(old + timedelta(minutes=i), 10 + i, 40) for i in range(12)])
        detail = zoom()
        assert detail["periodSeconds"] == 0
        assert [p[1] for p in detail["sensors"][0]["points"]] == list(range(10, 21))


if __name__ == "__main__":
    check()
    print("PASS: chart ranges, coverage, sparse readings, weighted averages and bounded payloads")
