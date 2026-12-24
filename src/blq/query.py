"""
Pythonic query API for blq.

This module provides a fluent interface for querying log data,
built on top of DuckDB's relational API.

Example usage:
    from blq.query import LogQuery, LogStore

    # Query stored events
    store = LogStore.open()
    results = (
        store.events()
        .filter(severity="error")
        .filter(ref_file="%main%")  # LIKE pattern
        .select("ref_file", "ref_line", "message")
        .order_by("ref_line")
        .limit(10)
        .df()
    )

    # Query a log file directly
    results = (
        LogQuery.from_file("build.log")
        .filter(severity=["error", "warning"])  # IN clause
        .df()
    )
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

import duckdb

if TYPE_CHECKING:  # pandas is slow to import; only annotations need it here
    import pandas as pd  # type: ignore[import-untyped]

# Must match blq.commands.core.BIRD_DIR (not imported to avoid circular import)
LQ_DIR = ".bird"


class LogQuery:
    """Fluent query builder for log data.

    Wraps a DuckDB relation and provides a Pythonic interface
    for filtering, selecting, ordering, and retrieving results.

    Operations are deferred and executed when a terminal method
    (df(), count(), fetchall(), etc.) is called.
    """

    def __init__(self, rel: duckdb.DuckDBPyRelation, conn: duckdb.DuckDBPyConnection):
        """Initialize with a DuckDB relation.

        Args:
            rel: The underlying DuckDB relation
            conn: The connection (kept for potential future operations)
        """
        self._rel = rel
        self._conn = conn
        self._filters: list[str] = []
        self._select_cols: list[str] | None = None
        self._order_cols: list[str] | None = None
        self._limit_n: int | None = None

    @classmethod
    def from_relation(
        cls,
        rel: duckdb.DuckDBPyRelation,
        conn: duckdb.DuckDBPyConnection,
    ) -> LogQuery:
        """Create a LogQuery from an existing relation."""
        return cls(rel, conn)

    @classmethod
    def from_sql(
        cls,
        conn: duckdb.DuckDBPyConnection,
        sql: str,
        params: Sequence[Any] | None = None,
    ) -> LogQuery:
        """Create a LogQuery from a SQL query.

        Args:
            conn: DuckDB connection
            sql: SQL query string
            params: Optional query parameters

        Returns:
            LogQuery wrapping the query result
        """
        if params:
            rel = conn.sql(sql, params=params)
        else:
            rel = conn.sql(sql)
        return cls(rel, conn)

    @classmethod
    def from_table(cls, conn: duckdb.DuckDBPyConnection, table_name: str) -> LogQuery:
        """Create a LogQuery from a table, view, or table-returning macro.

        Args:
            conn: DuckDB connection
            table_name: Name of table/view or macro call like "blq_load_events()"

        Returns:
            LogQuery wrapping the table
        """
        # Handle table-returning macros (contain parentheses)
        if "(" in table_name:
            return cls(conn.sql(f"SELECT * FROM {table_name}"), conn)
        return cls(conn.table(table_name), conn)

    @classmethod
    def from_parquet(
        cls,
        path: str | Path,
        conn: duckdb.DuckDBPyConnection | None = None,
        hive_partitioning: bool = True,
    ) -> LogQuery:
        """Create a LogQuery from parquet file(s).

        Args:
            path: Path to parquet file or glob pattern
            conn: DuckDB connection (creates new if None)
            hive_partitioning: Enable Hive-style partitioning

        Returns:
            LogQuery wrapping the parquet data
        """
        if conn is None:
            conn = duckdb.connect(":memory:")

        path_str = str(path)
        rel = conn.read_parquet(path_str, hive_partitioning=hive_partitioning)
        return cls(rel, conn)

    @classmethod
    def from_file(
        cls,
        path: str | Path,
        format: str = "auto",
        conn: duckdb.DuckDBPyConnection | None = None,
    ) -> LogQuery:
        """Create a LogQuery from a log file using duck_hunt.

        Args:
            path: Path to log file
            format: Log format hint (default: "auto")
            conn: DuckDB connection (creates new if None)

        Returns:
            LogQuery wrapping the parsed log data

        Raises:
            duckdb.Error: If duck_hunt extension not available
        """
        if conn is None:
            conn = duckdb.connect(":memory:")

        # Load duck_hunt extension
        try:
            conn.execute("LOAD duck_hunt")
        except duckdb.Error:
            raise duckdb.Error(
                "duck_hunt extension required for parsing log files. "
                "Run 'blq init' to install required extensions."
            )

        path_str = str(Path(path).resolve())
        rel = conn.sql(
            "SELECT * FROM read_duck_hunt_log($1, $2)",
            params=[path_str, format],
        )
        return cls(rel, conn)

    @classmethod
    def from_content(
        cls,
        content: str,
        format: str = "auto",
        conn: duckdb.DuckDBPyConnection | None = None,
    ) -> LogQuery:
        """Create a LogQuery from inline log content using duck_hunt.

        Uses scalarfs data: URLs to parse content without temp files.
        Falls back to parse_duck_hunt_log if scalarfs unavailable.

        Args:
            content: Log content to parse
            format: Log format hint (default: "auto")
            conn: DuckDB connection (creates new if None)

        Returns:
            LogQuery wrapping the parsed log data

        Raises:
            duckdb.Error: If duck_hunt extension not available
        """
        if conn is None:
            conn = duckdb.connect(":memory:")

        # Load duck_hunt extension
        try:
            conn.execute("LOAD duck_hunt")
        except duckdb.Error:
            raise duckdb.Error(
                "duck_hunt extension required for parsing log content. "
                "Run 'blq init' to install required extensions."
            )

        # Try scalarfs data: URL first (more efficient for large content)
        try:
            conn.execute("LOAD scalarfs")
            # Use data+varchar: protocol for raw string content
            data_url = f"data+varchar:{content}"
            rel = conn.sql(
                "SELECT * FROM read_duck_hunt_log($1, $2)",
                params=[data_url, format],
            )
        except duckdb.Error:
            # Fall back to parse_duck_hunt_log (scalar function)
            rel = conn.sql(
                "SELECT * FROM parse_duck_hunt_log($1, $2)",
                params=[content, format],
            )

        return cls(rel, conn)

    # -------------------------------------------------------------------------
    # Filter methods
    # -------------------------------------------------------------------------

    def filter(self, _condition: str | None = None, **kwargs: Any) -> LogQuery:
        """Filter rows by conditions.

        Can be called with a raw SQL condition string or keyword arguments.

        Keyword argument patterns:
            column=value         -> column = 'value'
            column=[v1, v2]      -> column IN ('v1', 'v2')
            column="%pattern%"   -> column ILIKE '%pattern%'

        Args:
            _condition: Raw SQL WHERE condition (optional)
            **kwargs: Column=value filter conditions

        Returns:
            Self for chaining

        Examples:
            .filter(severity="error")
            .filter(severity=["error", "warning"])
            .filter(ref_file="%main%")
            .filter("ref_line > 100")
        """
        if _condition:
            self._filters.append(_condition)

        for col, val in kwargs.items():
            condition = self._build_condition(col, val)
            self._filters.append(condition)

        return self

    def _build_condition(self, column: str, value: Any) -> str:
        """Build a SQL condition from a column and value."""
        if value is None:
            return f"{column} IS NULL"

        if isinstance(value, (list, tuple)):
            # IN clause for multiple values
            if not value:
                return "FALSE"  # Empty list matches nothing
            quoted = ", ".join(f"'{v}'" for v in value)
            return f"{column} IN ({quoted})"

        if isinstance(value, str):
            # Check for LIKE patterns
            if value.startswith("%") or value.endswith("%"):
                return f"{column} ILIKE '{value}'"
            # Check for NOT pattern
            if value.startswith("!"):
                return f"{column} != '{value[1:]}'"
            # Regular equality
            return f"{column} = '{value}'"

        if isinstance(value, bool):
            return f"{column} = {str(value).upper()}"

        if isinstance(value, (int, float)):
            return f"{column} = {value}"

        # Default to string comparison
        return f"{column} = '{value}'"

    def exclude(self, **kwargs: Any) -> LogQuery:
        """Exclude rows matching conditions (NOT filter).

        Args:
            **kwargs: Column=value conditions to exclude

        Returns:
            Self for chaining

        Example:
            .exclude(severity="info")  # NOT severity = 'info'
        """
        for col, val in kwargs.items():
            condition = self._build_condition(col, val)
            self._filters.append(f"NOT ({condition})")
        return self

    def where(self, condition: str) -> LogQuery:
        """Add a raw SQL WHERE condition.

        Args:
            condition: SQL condition string

        Returns:
            Self for chaining
        """
        self._filters.append(condition)
        return self

    # -------------------------------------------------------------------------
    # Projection methods
    # -------------------------------------------------------------------------

    def select(self, *columns: str) -> LogQuery:
        """Select specific columns.

        Args:
            *columns: Column names to select

        Returns:
            Self for chaining

        Example:
            .select("ref_file", "ref_line", "message")
        """
        self._select_cols = list(columns)
        return self

    def order_by(self, *columns: str, desc: bool = False) -> LogQuery:
        """Order results by columns.

        Args:
            *columns: Column names to order by
            desc: If True, order descending

        Returns:
            Self for chaining

        Example:
            .order_by("ref_line")
            .order_by("severity", "ref_line", desc=True)
        """
        if desc:
            self._order_cols = [f"{col} DESC" for col in columns]
        else:
            self._order_cols = list(columns)
        return self

    def limit(self, n: int) -> LogQuery:
        """Limit number of results.

        Args:
            n: Maximum number of rows to return

        Returns:
            Self for chaining
        """
        self._limit_n = n
        return self

    # -------------------------------------------------------------------------
    # Execution methods
    # -------------------------------------------------------------------------

    def _build(self) -> duckdb.DuckDBPyRelation:
        """Build the final relation with all deferred operations."""
        rel = self._rel

        # Apply filters first
        if self._filters:
            combined = " AND ".join(f"({f})" for f in self._filters)
            rel = rel.filter(combined)

        # Order before select (in case order column not in select)
        if self._order_cols:
            rel = rel.order(", ".join(self._order_cols))

        # Select columns
        if self._select_cols:
            rel = rel.select(", ".join(self._select_cols))

        # Limit last
        if self._limit_n is not None:
            rel = rel.limit(self._limit_n)

        return rel

    def df(self) -> pd.DataFrame:
        """Execute query and return results as pandas DataFrame."""
        return self._build().df()

    def fetchall(self) -> list[tuple]:
        """Execute query and return all rows as list of tuples."""
        return self._build().fetchall()

    def fetchone(self) -> tuple | None:
        """Execute query and return first row."""
        return self._build().fetchone()

    def count(self) -> int:
        """Return count of matching rows."""
        rel = self._rel
        if self._filters:
            combined = " AND ".join(f"({f})" for f in self._filters)
            rel = rel.filter(combined)
        result = rel.aggregate("COUNT(*) as cnt").fetchone()
        return result[0] if result else 0

    def exists(self) -> bool:
        """Check if any rows match the query."""
        return self.count() > 0

    # -------------------------------------------------------------------------
    # Inspection methods
    # -------------------------------------------------------------------------

    @property
    def columns(self) -> list[str]:
        """Get list of column names."""
        return self._rel.columns

    @property
    def dtypes(self) -> list[str]:
        """Get list of column types."""
        return [str(t) for t in self._rel.dtypes]

    def describe(self) -> pd.DataFrame:
        """Get statistical description of the data."""
        return self._rel.describe().df()

    def show(self, n: int = 10) -> None:
        """Print first n rows to stdout."""
        self._build().limit(n).show()

    def explain(self) -> str:
        """Get the query execution plan."""
        return self._build().explain()

    # -------------------------------------------------------------------------
    # Aggregation methods
    # -------------------------------------------------------------------------

    def group_by(self, *columns: str) -> LogQueryGrouped:
        """Group by columns for aggregation.

        Args:
            *columns: Column names to group by

        Returns:
            LogQueryGrouped for aggregation operations
        """
        return LogQueryGrouped(self, list(columns))

    def value_counts(self, column: str) -> pd.DataFrame:
        """Count occurrences of each value in a column.

        Args:
            column: Column to count values for

        Returns:
            DataFrame with value counts
        """
        rel = self._rel
        if self._filters:
            combined = " AND ".join(f"({f})" for f in self._filters)
            rel = rel.filter(combined)
        return rel.aggregate(f"{column}, COUNT(*) as count").order("count DESC").df()


class LogQueryGrouped:
    """Grouped query for aggregation operations."""

    def __init__(self, query: LogQuery, group_cols: list[str]):
        self._query = query
        self._group_cols = group_cols

    def count(self) -> pd.DataFrame:
        """Count rows in each group."""
        return self._aggregate("COUNT(*) as count")

    def sum(self, column: str) -> pd.DataFrame:
        """Sum values in each group."""
        return self._aggregate(f"SUM({column}) as sum")

    def avg(self, column: str) -> pd.DataFrame:
        """Average values in each group."""
        return self._aggregate(f"AVG({column}) as avg")

    def min(self, column: str) -> pd.DataFrame:
        """Minimum value in each group."""
        return self._aggregate(f"MIN({column}) as min")

    def max(self, column: str) -> pd.DataFrame:
        """Maximum value in each group."""
        return self._aggregate(f"MAX({column}) as max")

    def agg(self, **aggregations: str) -> pd.DataFrame:
        """Custom aggregations.

        Args:
            **aggregations: name=expression pairs

        Example:
            .agg(total="SUM(amount)", avg_amount="AVG(amount)")
        """
        agg_exprs = [f"{expr} as {name}" for name, expr in aggregations.items()]
        return self._aggregate(", ".join(agg_exprs))

    def _aggregate(self, agg_expr: str) -> pd.DataFrame:
        """Execute aggregation."""
        rel = self._query._rel
        if self._query._filters:
            combined = " AND ".join(f"({f})" for f in self._query._filters)
            rel = rel.filter(combined)

        group_expr = ", ".join(self._group_cols)
        return rel.aggregate(f"{group_expr}, {agg_expr}").df()


class LogStore:
    """Manages the .bird log repository.

    Provides access to stored events and metadata about runs.

    Example:
        store = LogStore.open()  # Find .bird in current/parent dirs
        store = LogStore("/path/to/.bird")  # Explicit path

        # Query events
        errors = store.events().filter(severity="error").df()

        # Get run info
        runs = store.runs()
        latest = store.latest_run()
    """

    def __init__(
        self,
        lq_dir: Path,
        conn: duckdb.DuckDBPyConnection | None = None,
    ):
        """Initialize LogStore.

        Args:
            lq_dir: Path to .bird directory
            conn: Optional existing connection (overrides blq.duckdb)
        """
        self._lq_dir = Path(lq_dir)
        self._logs_dir = self._lq_dir / "logs"

        if conn is not None:
            # Use provided connection
            self._conn = conn
            self._schema_loaded = False
            self._using_db_file = False
        else:
            # Check for blq.duckdb
            db_path = self._lq_dir / "blq.duckdb"
            if db_path.exists():
                # Open the database (views and macros are pre-loaded)
                # Note: We use read-write to allow updating blq_base_path macro
                # DuckDB handles concurrent reads safely
                self._conn = duckdb.connect(str(db_path))
                # Override blq_base_path to use actual absolute path
                logs_path = self._logs_dir.resolve()
                self._conn.execute(f"CREATE OR REPLACE MACRO blq_base_path() AS '{logs_path}'")
                self._schema_loaded = True  # Schema already in database
                self._using_db_file = True
            else:
                # Fall back to in-memory + load schema (backward compatibility)
                self._conn = duckdb.connect(":memory:")
                self._schema_loaded = False
                self._using_db_file = False

    @classmethod
    def open(cls, path: Path | str | None = None) -> LogStore:
        """Open a LogStore, finding .bird directory if not specified.

        Args:
            path: Optional path to .bird directory

        Returns:
            LogStore instance

        Raises:
            FileNotFoundError: If .bird directory not found
        """
        if path is not None:
            lq_dir = Path(path)
        else:
            lq_dir = cls._find_lq_dir()

        if not lq_dir.exists():
            raise FileNotFoundError(f".bird directory not found: {lq_dir}")

        return cls(lq_dir)

    @classmethod
    def from_parquet_root(cls, path: Path | str) -> LogStore:
        """Create a LogStore from a raw parquet directory with hive partitioning.

        Use this for querying global synced projects or custom parquet directories
        that don't have the full .bird structure (no schema.sql).

        The directory should contain hive-partitioned parquet files:
            path/hostname=X/namespace=Y/project=Z/date=D/source=S/*.parquet

        Args:
            path: Path to parquet root directory

        Returns:
            LogStore instance configured for raw parquet queries
        """
        parquet_root = Path(path).expanduser().resolve()
        if not parquet_root.exists():
            raise FileNotFoundError(f"Parquet directory not found: {parquet_root}")

        # Create a connection with a view over the parquet files
        conn = duckdb.connect(":memory:")

        # Create blq_events view from parquet files with hive partitioning
        # This makes hostname, namespace, project, date, source available as columns
        # Use explicit hive partition pattern - DuckDB's ** glob doesn't follow symlinks,
        # but explicit patterns like hostname=*/... do work through symlinks
        parquet_glob = str(
            parquet_root  # Either .bird, ~/.bird/projects, etc.
            / "hostname=*"
            / "namespace=*"
            / "project=*"  # This allows us to traverse symlinks
            / "**"
            / "*.parquet"  # Specific project repo structure
        )
        conn.execute(f"""
            CREATE OR REPLACE VIEW blq_events AS
            SELECT *
            FROM read_parquet('{parquet_glob}',
                hive_partitioning=true,
                union_by_name=true,
                filename=true
            )
        """)

        # Create instance with special handling for raw parquet
        # We use the parquet_root as both lq_dir and logs_dir
        instance = cls.__new__(cls)
        instance._lq_dir = parquet_root
        instance._logs_dir = parquet_root
        instance._conn = conn
        instance._schema_loaded = True  # Skip schema loading
        return instance

    @classmethod
    def _find_lq_dir(cls) -> Path:
        """Find .bird directory in current or parent directories."""
        from blq.ownership import is_ours

        cwd = Path.cwd()
        for p in [cwd, *list(cwd.parents)]:
            lq_path = p / LQ_DIR
            if lq_path.exists() and is_ours(lq_path):
                return lq_path
        raise FileNotFoundError(f"{LQ_DIR} directory not found. Run 'blq init' to initialize.")

    def _ensure_schema(self) -> None:
        """Load schema if not already loaded."""
        if self._schema_loaded:
            return

        # Set up blq_base_path macro
        logs_path = self._logs_dir.resolve()
        self._conn.execute(f"CREATE OR REPLACE MACRO blq_base_path() AS '{logs_path}'")

        # Load schema file
        schema_path = self._lq_dir / "schema.sql"
        if schema_path.exists():
            schema_sql = schema_path.read_text()
            for stmt in schema_sql.split(";"):
                stmt = stmt.strip()
                if not stmt:
                    continue
                # Skip blq_base_path definition (we set it above)
                if (
                    "blq_base_path()" in stmt
                    and "CREATE" in stmt.upper()
                    and "MACRO" in stmt.upper()
                ):
                    continue
                # Skip pure comments
                lines = [
                    line
                    for line in stmt.split("\n")
                    if line.strip() and not line.strip().startswith("--")
                ]
                if not lines:
                    continue
                try:
                    self._conn.execute(stmt)
                except duckdb.Error:
                    pass  # Ignore schema errors

        self._schema_loaded = True

    @property
    def path(self) -> Path:
        """Path to .bird directory."""
        return self._lq_dir

    @property
    def logs_path(self) -> Path:
        """Path to logs directory."""
        return self._logs_dir

    @property
    def connection(self) -> duckdb.DuckDBPyConnection:
        """Get the underlying DuckDB connection."""
        self._ensure_schema()
        return self._conn

    def events(self) -> LogQuery:
        """Query stored events.

        Returns:
            LogQuery for filtering/selecting events
        """
        self._ensure_schema()
        return LogQuery.from_table(self._conn, "blq_load_events()")

    def errors(self) -> LogQuery:
        """Query stored errors (convenience method).

        Returns:
            LogQuery filtered to severity='error'
        """
        return self.events().filter(severity="error")

    def warnings(self) -> LogQuery:
        """Query stored warnings (convenience method).

        Returns:
            LogQuery filtered to severity='warning'
        """
        return self.events().filter(severity="warning")

    def runs(self) -> pd.DataFrame:
        """Get summary of all runs (invocations in BIRD mode).

        Returns:
            DataFrame with run_id, source_name, started_at, metadata, etc.
        """
        self._ensure_schema()
        return self._conn.sql("""
            SELECT
                run_id,
                source_name,
                source_type,
                command,
                started_at,
                completed_at,
                exit_code,
                cwd,
                executable_path,
                hostname,
                platform,
                arch,
                git_commit,
                git_branch,
                git_dirty,
                ci
            FROM blq_load_runs()
            ORDER BY run_id DESC
        """).df()

    def run(self, run_id: int) -> LogQuery:
        """Query events from a specific run.

        Args:
            run_id: The run ID to query

        Returns:
            LogQuery filtered to the specified run
        """
        return self.events().filter(run_id=run_id)

    def latest_run(self) -> int | None:
        """Get the latest run ID.

        Returns:
            Latest run_id or None if no runs
        """
        self._ensure_schema()
        result = self._conn.sql("SELECT MAX(run_id) FROM blq_load_events()").fetchone()
        return result[0] if result and result[0] is not None else None

    def event(self, run_id: int, event_id: int) -> dict[str, Any] | None:
        """Get a specific event by reference.

        Args:
            run_id: Run ID
            event_id: Event ID within the run

        Returns:
            Event as dict or None if not found
        """
        result = self.events().filter(run_id=run_id, event_id=event_id).fetchone()
        if result is None:
            return None

        columns = self.events().columns
        return dict(zip(columns, result))

    def has_data(self) -> bool:
        """Check if the store has any data (excluding placeholder files)."""
        if not self._logs_dir.exists():
            return False
        # Exclude placeholder files (source=_placeholder)
        for p in self._logs_dir.rglob("*.parquet"):
            if "_placeholder" not in str(p):
                return True
        return False
