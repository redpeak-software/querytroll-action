"""All billing arithmetic stays decimal until serialization."""

from decimal import Decimal as D, DecimalException, ROUND_CEILING, ROUND_HALF_UP

from .inputs import parse_json, require

SIZES = ("XS", "S", "M", "L", "XL", "2XL", "3XL", "4XL")
ALIASES = dict(
    zip(("XSMALL", "SMALL", "MEDIUM", "LARGE", "XLARGE", "2XLARGE", "3XLARGE", "4XLARGE"), SIZES)
)
ALIASES.update({"XXLARGE": "2XL", "XXXLARGE": "3XL", "XXXXLARGE": "4XL"})


def amount(value, minimum="0", maximum="1e15"):
    require(isinstance(value, (int, D, str)) and not isinstance(value, bool), "expected a number")
    number = D(value)
    require(number.is_finite() and D(minimum) <= number <= D(maximum), "number outside range")
    return number


def money(value):
    return value.quantize(D(".01"), rounding=ROUND_HALF_UP)


def key(name):
    return name.replace('"', "").upper()


def lookback_days(row):
    """Maximum calendar offset covered by this table's filtered read estimate."""
    days = row.get("filtered_lookback_days", 1)
    require(type(days) is int and 0 <= days <= 36600,
            "filtered_lookback_days must be an integer from 0 to 36600")
    return days


class Catalog:
    engine = "snowflake"

    def __init__(self, metadata, stats_path=None):
        self.rate = amount(metadata["usd_per_credit"], "0.01", "1000")
        self.runs = amount(metadata["runs_per_day"], "0.00001", "86400")
        self.days = amount(metadata.get("days_per_month", 30), "1", "31")
        self.default = metadata["default_warehouse"]
        self.warehouses = {key(k): v for k, v in metadata["warehouses"].items()}
        require(len(self.warehouses) == len(metadata["warehouses"]), "duplicate warehouse")
        self.tables = {}
        self.lookbacks = {}
        for name, row in metadata.get("tables", {}).items():
            gb = amount(row["gb"]) if "gb" in row else amount(row["BYTES"], maximum="1e24") / 10**9
            reduced = amount(row.get("filtered_gb", gb), maximum=gb)
            keys = row.get("cluster_keys", [])
            require(isinstance(keys, list), "cluster_keys must be an array")
            require(key(name) not in self.tables, "duplicate table")
            self.tables[key(name)] = (gb, reduced, {key(k) for k in keys})
            self.lookbacks[key(name)] = lookback_days(row)
        self.schedules = metadata.get("schedules", {})
        self.warehouse(self.default)

        self.stats = {}
        if stats_path:
            self.load_stats(stats_path)

    def load_stats(self, path):
        data = path.read_text("utf-8")
        try:
            try:
                rows = parse_json(data)
            except ValueError:
                if self.engine != "bigquery":
                    return
                rows = [parse_json(line) for line in data.splitlines() if line.strip()]
        except ValueError:
            return
        if isinstance(rows, dict):
            rows = rows.get("tables", rows)
        if isinstance(rows, dict):
            if {"BYTES", "TOTAL_LOGICAL_BYTES"} & {k.upper() for k in rows}:
                rows = [rows]
            else:
                rows = [dict(v, NAME=k) for k, v in rows.items() if isinstance(v, dict)]
        if not isinstance(rows, list):
            return
        for row in rows:
            if not isinstance(row, dict):
                continue
            try:
                fields = {k.upper(): v for k, v in row.items()}
                if self.engine == "bigquery" and "TOTAL_LOGICAL_BYTES" in fields:
                    fields["BYTES"] = fields["TOTAL_LOGICAL_BYTES"]
                    fields["ROW_COUNT"] = fields.get("TOTAL_ROWS")
                require(fields.get("NAME") or fields.get("TABLE_NAME"), "missing table")
                name = fields.get("NAME") or ".".join(
                    fields[k]
                    for k in ("TABLE_CATALOG", "TABLE_SCHEMA", "TABLE_NAME")
                    if fields.get(k)
                )
                require(isinstance(name, str) and name, "missing name")
                size = amount(fields["BYTES"], maximum="1e24")
                require(size == int(size), "invalid byte count")
                count = fields.get("ROW_COUNT")
                if count is not None:
                    count = amount(count, maximum="1e24")
                    require(count == int(count), "invalid row count")
                name = key(name)
                if self.engine == "bigquery" and amount(fields.get("TOTAL_PARTITIONS") or 0) > 0:
                    self.partitioned[name] = True
                self.stats[name] = None if name in self.stats else (size / 10**9, count)
            except (ValueError, KeyError, TypeError, DecimalException):
                continue

    @staticmethod
    def lookup(mapping, name):
        if name in mapping:
            return mapping[name]
        matches = [
            v for k, v in mapping.items() if k.endswith("." + name) or name.endswith("." + k)
        ]
        return matches[0] if len(matches) == 1 else None

    def resolve(self, name):
        name = key(name)
        original = self.lookup(self.tables, name)
        stats = self.lookup(self.stats, name)
        if stats is None:
            require(original is not None, "missing or ambiguous table metadata")
            return (*original, False, None)
        gb, count = stats
        reduced, keys = gb, set()
        if original:
            old, filtered, keys = original
            if filtered < old:
                reduced = min(filtered, gb)
        return gb, reduced, keys, True, count

    def table(self, name):
        return self.resolve(name)[:3]

    def warehouse(self, name):
        row = self.warehouses[key(name)]
        size = key(row.get("size", name)).replace("-", "").replace(" ", "")
        size = ALIASES.get(size, size)
        require(size in SIZES, "unsupported warehouse size")
        credits = amount(row.get("credits_per_hour", 2 ** SIZES.index(size)), "0.001", "100000")
        speed = amount(row["gb_per_second"], "0.000001", "1000000")
        minimum = amount(row.get("minimum_seconds", 60), "1", "3600")
        require(minimum == int(minimum), "minimum seconds must be integral")
        return size, credits, speed, minimum

    def quote(self, uid, warehouse, scanned, factor):
        size, hourly, speed, minimum = self.warehouse(warehouse)
        runs = amount(self.schedules.get(uid, self.runs), "0.00001", "86400")
        seconds = max(minimum, (scanned * factor / speed).to_integral_value(rounding=ROUND_CEILING))
        credit_seconds = seconds * hourly
        credits = credit_seconds / 3600
        count = runs * self.days
        return dict(
            warehouse=warehouse,
            size=size,
            gb_scanned=scanned,
            gb_per_second=speed,
            work_factor=factor,
            minimum_seconds=minimum,
            seconds=int(seconds),
            credits_per_hour=hourly,
            runs_per_day=runs,
            credits_per_run=credits.quantize(D("0.000001"), rounding=ROUND_HALF_UP),
            monthly_credits=(credits * count).quantize(D("0.000001"), rounding=ROUND_HALF_UP),
            usd_per_run=money(credit_seconds * self.rate / 3600),
            monthly_usd=money(credit_seconds * self.rate * count / 3600),
        )
