from __future__ import annotations

import logging
import sqlite3
import threading
import time

from datetime import datetime
from pathlib import Path
from typing import Optional

from mesh_collector.config import Config


SCHEMA_FILE = Path(__file__).parent / "schema.sql"




# In-place upgrades, keyed by the version an archive is *at*: each rung names the
# version it arrives at and the statements that get it there.
#
# Only MINOR and PATCH bumps belong here, and only the additive kind schema.sql
# already promises readers — ALTER TABLE ADD COLUMN, or nothing at all. That
# restriction is what makes a rung safe to apply without understanding the rows:
# adding a column cannot lose data, cannot reinterpret a value, and leaves every
# existing reader correct. Anything that rewrites or drops is a MAJOR bump and
# takes the rebuild path, where the operator has to authorize the loss
# explicitly.
#
# "Nothing at all" is a real rung, not a degenerate one: a MINOR bump that only
# adds meta keys has no DDL to run, because meta rows are written by the running
# collector rather than by this ladder. The rung still exists so the stamp moves
# — an archive left reading 0.10.0 while carrying 0.11.0's keys would be lying
# to readers about what they may find in it.
#
# A PATCH rung is empty for a stronger reason: there is nothing it *could* run.
# 0.12.1 corrects two column defaults, and SQLite keeps a default in the table's
# own DDL, reachable only by rewriting the table — which is the MAJOR-shaped
# work this ladder refuses by construction. So an existing archive keeps the old
# defaults until something rebuilds it, and only a rebuilt one is spelled the
# corrected way. That is sufficient rather than a compromise: the defaults being
# corrected were never reached, because upsert_node names every column it
# writes. The bump is for the next person reading schema.sql, not for the rows.
#
# A ladder rather than a map so multiple versions can be crossed in one startup:
# a 0.9.0 archive meeting a future 0.11.0 walks 0.9.0 -> 0.10.0 -> 0.11.0. A
# version with no rung is not an error here — it simply falls through to the
# rebuild gate, which is where an unrecognized or foreign database belongs.
#
# Added columns get no DEFAULT on purpose. An upgraded row's value is unknown,
# and NULL is how this schema says so; see the `emoji` prose in schema.sql.
_UPGRADES: dict[str, tuple[str, list[str]]] = {
  "0.9.0": ("0.10.0", [
    "ALTER TABLE messages ADD COLUMN emoji INTEGER",
    "ALTER TABLE direct_messages ADD COLUMN emoji INTEGER",
  ]),
  # 0.11.0 is meta keys only (firmware_version, firmware_channel), which the
  # collector publishes itself at startup — see _publish_firmware.
  "0.10.0": ("0.11.0", []),
  # 0.12.0 is one meta key (tidy_log_local_node), written by the running
  # collector as it groups the tidy log's Self entries — see selflog.py.
  "0.11.0": ("0.12.0", []),
  # 0.12.1 drops DEFAULT 0 from nodes.via_mqtt and nodes.has_public_key. No DDL
  # for the same reason as above, and none is owed — see the PATCH paragraph.
  "0.12.0": ("0.12.1", []),
}




class SchemaVersionMismatch(RuntimeError):
  """Raised when the database predates schema.sql and a rebuild wasn't authorized."""




class Storage:
  """SQLite storage layer for nodes, messages, and direct messages."""

  def __init__(self) -> None:
    self.db_path = Path(Config.get("DB_PATH"))
    self.db_path.parent.mkdir(parents=True, exist_ok=True)

    self.conn = sqlite3.connect(
      self.db_path,
      check_same_thread=False,
    )
    self.conn.row_factory = sqlite3.Row

    # One connection shared by two threads when transmitting is on: meshtastic's
    # reader thread (pubsub callbacks) and the main thread (the control drain).
    # sqlite3 serializes individual statements, but `with self.conn:` transaction
    # scope is per-connection, so unlocked writers can commit or roll back each
    # other's half-done work. Reentrant because upsert/insert methods call the
    # prune methods while already holding it. Callers never see this lock.
    self._lock = threading.RLock()

    with self.conn:
      self.conn.execute("PRAGMA foreign_keys = ON;")
      self.conn.execute("PRAGMA journal_mode = WAL;")
      self.conn.execute("PRAGMA synchronous = NORMAL;")
      self.conn.execute("PRAGMA busy_timeout = 3000;")

    self._initialize_or_upgrade_database()

    self._node_insert_count = 0
    self._message_insert_count = 0
    self._dm_insert_count = 0
    self._prune_interval = Config.get("PRUNE_INTERVAL")




  def _read_schema_version(self) -> str:
    # encoding named rather than left to the locale: schema.sql's comments are
    # full of em dashes, and a service started without LANG set can resolve a
    # preferred encoding that cannot decode them — which would be a startup
    # crash on a file this code has to read before it can do anything at all.
    with open(SCHEMA_FILE, "r", encoding="utf-8") as f:
      first_line = f.readline().strip()
    if first_line.startswith("-- schema_version:"):
      return first_line.split(":", 1)[1].strip()
    return "0.0.0"




  def _get_db_schema_version(self) -> str:
    try:
      row = self.conn.execute(
        "SELECT value FROM meta WHERE key='schema_version';"
      ).fetchone()
      return row["value"] if row else "0.0.0"
    except sqlite3.OperationalError:
      return "0.0.0"




  def _backup_database(self, reason: str = "pre-rebuild") -> Path:
    """Write a timestamped copy of the database beside it, and return its path.

    Uses VACUUM INTO rather than a file copy so the snapshot is consistent even
    though the database is in WAL mode.

    `reason` only names the backup in the log. It exists because there are now
    two callers wanting very different things from the same file: a rebuild is
    about to destroy this archive, an in-place upgrade is about to alter it and
    expects to succeed. Someone reading the journal afterwards needs to know
    which one they are looking at.
    """
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup_path = self.db_path.with_name(f"{self.db_path.name}.{stamp}.bak")

    if backup_path.exists():
      raise FileExistsError(f"Refusing to overwrite existing backup {backup_path}")

    self.conn.execute("VACUUM INTO ?", (str(backup_path),))
    logging.warning("Wrote %s backup to %s", reason, backup_path)

    return backup_path




  def _plan_upgrade(self, db_version: str, schema_version: str) -> Optional[list[tuple[str, list[str]]]]:
    """Walk _UPGRADES from `db_version` and return the rungs reaching `schema_version`.

    Returns None when the ladder cannot get there — a missing rung, or a chain
    that stops short — and None means "not upgradable in place", which is the
    rebuild gate's business rather than an error here.

    The whole path is resolved before anything is applied, deliberately. Applying
    rungs as they are found would let a chain that runs out halfway leave the
    archive at a version no reader has ever been told about, with a rebuild as
    the only way back. Either every rung applies or none do.
    """
    rungs: list[tuple[str, list[str]]] = []
    version = db_version
    # Bounded by the ladder's own size: every step consumes a distinct key, so a
    # cycle (0.9.0 -> 0.10.0 -> 0.9.0, written by hand one day) terminates here
    # instead of spinning.
    for _ in range(len(_UPGRADES)):
      if version == schema_version:
        return rungs
      rung = _UPGRADES.get(version)
      if rung is None:
        return None
      version, statements = rung
      rungs.append((version, statements))

    return rungs if version == schema_version else None




  def _upgrade_in_place(self, db_version: str, rungs: list[tuple[str, list[str]]]) -> None:
    """Apply resolved upgrade rungs to the existing database, keeping its rows.

    A backup is written first and the whole ladder runs in one transaction, so
    the archive is either fully upgraded or untouched. If a statement fails —
    the column already exists, say, because someone patched it by hand — the
    exception propagates and the collector refuses to start. That is the right
    end: the backup is on disk, and a half-understood archive should not be
    written to.
    """
    self._backup_database("pre-upgrade")

    with self.conn:
      # sqlite3 opens a transaction implicitly only ahead of DML, so these ALTERs
      # would otherwise each commit on their own and a failure on the second rung
      # would leave the first applied with no version to describe it. SQLite's DDL
      # is transactional; Python's driver just needs telling.
      self.conn.execute("BEGIN")

      version = db_version
      for target, statements in rungs:
        for statement in statements:
          self.conn.execute(statement)
        # Stamped per rung rather than once at the end. Not for crash safety —
        # the transaction above means an interrupted ladder rolls back to the
        # version it started at, stamps and all — but so that each rung is a
        # complete step on its own terms: statements, then the version that
        # describes them. A rung that is added later and forgets its stamp is
        # then a visible omission rather than an invisible one.
        self.conn.execute(
          "INSERT OR REPLACE INTO meta (key, value) VALUES ('schema_version', ?)",
          (target,)
        )
        logging.info(
          "Upgraded database in place: %s -> %s (archive preserved)", version, target
        )
        version = target




  def _initialize_or_upgrade_database(self) -> None:
    """Create the schema, upgrade the database in place, or rebuild it.

    Three outcomes, in order of preference. A version this code knows how to
    reach by adding columns is upgraded in place and keeps every row. Anything
    else is a rebuild, which drops every table, so on an existing database it
    happens only when ALLOW_DESTRUCTIVE_REBUILD is set and only after a backup.

    The in-place path is tried first and deliberately narrowly: it handles the
    additive MINOR bumps schema.sql promises readers, and declines everything
    else rather than guessing. Declining costs nothing — the rebuild gate below
    is exactly where a database this code does not recognize should land.
    """
    schema_version = self._read_schema_version()
    db_version = self._get_db_schema_version()

    if schema_version == db_version:
      return

    # An existing database is one that holds tables, not one that names a
    # version. A pre-meta or foreign database also reads as "0.0.0", and
    # classifying it as fresh skipped the gate and the backup while
    # CREATE TABLE IF NOT EXISTS kept its old table shapes — which then got
    # stamped with the new version anyway.
    is_existing_database = self.conn.execute(
      "SELECT name FROM sqlite_master WHERE type='table' "
      "AND name NOT LIKE 'sqlite_%' LIMIT 1"
    ).fetchone() is not None

    # A fresh database is never upgraded, only built: it has no rows to preserve,
    # and "0.0.0" is the same answer a foreign database gives, so a rung keyed on
    # it would run ALTER TABLE against tables that do not exist.
    if is_existing_database:
      rungs = self._plan_upgrade(db_version, schema_version)
      if rungs:
        self._upgrade_in_place(db_version, rungs)
        return

    if is_existing_database and not Config.get("ALLOW_DESTRUCTIVE_REBUILD", False):
      raise SchemaVersionMismatch(
        f"Database at {self.db_path} is schema version {db_version}, but "
        f"schema.sql is {schema_version}. That is not a difference this code can "
        "settle by adding columns, so there is no in-place upgrade for it: "
        "upgrading rebuilds the database from scratch and discards every node "
        "and message it holds.\n"
        "\n"
        "To keep the archive, point DB_PATH at a database built by this version, "
        "or downgrade to the code that wrote this one.\n"
        "To discard it, re-run with ALLOW_DESTRUCTIVE_REBUILD enabled — a "
        "timestamped backup is written beside the database first."
      )

    logging.info("Initializing/upgrading database: %s -> %s", db_version, schema_version)

    # Fail before dropping anything if the backup can't be written.
    if is_existing_database:
      self._backup_database()

    with open(SCHEMA_FILE, "r", encoding="utf-8") as f:
      sql_script = f.read()

    with self.conn:
      if is_existing_database:
        existing_tables = self.conn.execute(
          "SELECT name FROM sqlite_master WHERE type='table';"
        ).fetchall()
        for row in existing_tables:
          table_name = row["name"]
          if table_name.startswith("sqlite_"):
            continue
          logging.info("Dropping table %s", table_name)
          self.conn.execute(f"DROP TABLE IF EXISTS {table_name};")

      logging.info("Rebuilding database schema")
      self.conn.executescript(sql_script)

      self.conn.execute(
        "INSERT OR REPLACE INTO meta (key, value) VALUES ('schema_version', ?)",
        (schema_version,)
      )

    logging.info("Database initialized/upgraded successfully")




  def get_meta(self, key: str) -> Optional[str]:
    with self._lock:
      # A read that arrives after close() gets the same answer as a read that
      # found nothing: None. Shutdown is not an error, and a packet still in
      # flight when the archive closes should not raise into the reader thread
      # and log a traceback on the way out.
      #
      # Reads only, and the asymmetry is deliberate — do not "finish the job"
      # by adding this to the writers. A write returning quietly after close
      # would swallow a message we were told to keep; letting it raise is the
      # honest outcome. The check lives inside the lock so it cannot race a
      # concurrent close().
      if self.conn is None:
        return None
      row = self.conn.execute(
        "SELECT value FROM meta WHERE key = ?", (key,)
      ).fetchone()
      return row["value"] if row else None




  def set_meta(self, key: str, value: str) -> None:
    with self._lock, self.conn:
      self.conn.execute(
        "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
        (key, value),
      )




  def set_meta_values(self, values: dict[str, str]) -> None:
    """Write several meta keys in one transaction, so readers never see a
    half-published policy."""
    with self._lock, self.conn:
      self.conn.executemany(
        "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
        sorted(values.items()),
      )




  def delete_meta(self, key: str) -> None:
    """Remove a meta key outright.

    For state whose absence means something — the tidy log's held Self record is
    deleted on a device swap, because an empty-but-present row would still name
    which key last held the old device's readings. Deleting a key that is not
    there is a no-op, which is what lets the swap path call this unconditionally.
    """
    with self._lock, self.conn:
      self.conn.execute("DELETE FROM meta WHERE key = ?", (key,))




  def get_channel_name(self, channel_index: int) -> Optional[str]:
    """The name the archive has for a channel index, or None if it has no row.

    Returns None after close() for the reason get_meta gives.
    """
    with self._lock:
      if self.conn is None:
        return None
      row = self.conn.execute(
        "SELECT name FROM channels WHERE channel_index = ?", (channel_index,)
      ).fetchone()
      return row["name"] if row else None




  def upsert_channel(self, channel_index: int, name: str) -> None:
    """Insert or update a channel.

    Raises on failure, like every other write in this class. It used to catch and
    log its own exceptions, which meant a channel that never got a row was
    indistinguishable at the call site from one that did: the sync counted it as
    done, logged "Channels synced successfully" over the top of the ERROR, and the
    collector went on to archive messages into a channel with no row — which every
    reader joins against, so those messages are in the archive and appear nowhere.

    Deciding how bad a failed channel write is belongs to the caller, because the
    caller is the only thing here that knows whether the rest of them landed.
    """
    with self._lock, self.conn:
      self.conn.execute(
        """INSERT INTO channels (channel_index, name)
           VALUES (?, ?)
           ON CONFLICT(channel_index) DO UPDATE SET
           name = excluded.name""",
        (channel_index, name)
      )




  def insert_message(
    self,
    message_id: int,
    channel_index: int,
    from_node: str,
    to_node: Optional[str],
    text: str,
    rx_time: int,
    hop_count: Optional[int],
    snr: Optional[float],
    rssi: Optional[int],
    reply_to: Optional[int] = None,
    via_mqtt: bool = False,
    emoji: Optional[int] = None,
  ) -> bool:
    """Insert channel message and periodically prune old messages.

    Returns True if inserted, False if duplicate.

    `emoji` defaults to None rather than 0 so that a caller which has not been
    taught about the flag writes "unknown" instead of asserting "not a reaction".
    Every caller in this project passes it explicitly; the default is for the one
    that gets written next.
    """
    with self._lock:
      with self.conn:
        cursor = self.conn.execute(
          """INSERT OR IGNORE INTO messages
             (message_id, channel_index, from_node, to_node, text, rx_time, hop_count, snr, rssi, reply_to, via_mqtt, emoji)
             VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
          (message_id, channel_index, from_node, to_node, text, rx_time, hop_count, snr, rssi, reply_to, int(via_mqtt), emoji),
        )
        inserted = cursor.rowcount > 0

      if inserted:
        self._message_insert_count += 1
        if self._message_insert_count >= self._prune_interval:
          self._prune_messages()
          self._message_insert_count = 0

      return inserted




  def insert_direct_message(
    self,
    message_id: int,
    from_node: str,
    to_node: Optional[str],
    text: str,
    rx_time: int,
    snr: Optional[float],
    rssi: Optional[int],
    reply_to: Optional[int] = None,
    via_mqtt: bool = False,
    emoji: Optional[int] = None,
  ) -> bool:
    """Insert direct message and periodically prune old messages.

    Returns True if inserted, False if duplicate. `emoji` carries the same
    tri-state as insert_message's, for the same reasons.
    """
    with self._lock:
      with self.conn:
        cursor = self.conn.execute(
          """INSERT OR IGNORE INTO direct_messages
             (message_id, from_node, to_node, text, rx_time, snr, rssi, reply_to, via_mqtt, emoji)
             VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
          (message_id, from_node, to_node, text, rx_time, snr, rssi, reply_to, int(via_mqtt), emoji),
        )
        inserted = cursor.rowcount > 0

      if inserted:
        self._dm_insert_count += 1
        if self._dm_insert_count >= self._prune_interval:
          self._prune_direct_messages()
          self._dm_insert_count = 0

      return inserted




  def get_node(self, node_id: str) -> Optional[dict]:
    """Retrieve a node by its node_id."""
    with self._lock:
      # Closed archive reads as "no such node" — see get_meta for why the reads
      # answer None and the writes are left to raise. This is the one the
      # receive path calls, so it is the one that decides whether a packet
      # arriving during shutdown produces a traceback.
      if self.conn is None:
        return None
      row = self.conn.execute(
        "SELECT * FROM nodes WHERE node_id = ?", (node_id,)
      ).fetchone()
      return dict(row) if row else None




  def upsert_node(
    self,
    node_id: str,
    short_name: Optional[str],
    long_name: Optional[str],
    hardware: Optional[str],
    role: Optional[str],
    last_seen: int,
    battery_level: Optional[int],
    voltage: Optional[float],
    snr: Optional[float],
    rssi: Optional[int],
    latitude: Optional[float],
    longitude: Optional[float],
    altitude: Optional[int],
    temperature: Optional[float] = None,
    humidity: Optional[float] = None,
    pressure: Optional[float] = None,
    channel_util: Optional[float] = None,
    air_util_tx: Optional[float] = None,
    uptime_seconds: Optional[int] = None,
    hops_away: Optional[int] = None,
    via_mqtt: Optional[bool] = None,
    has_public_key: Optional[bool] = None,
    lux: Optional[float] = None,
    iaq: Optional[int] = None,
    gas_resistance: Optional[float] = None,
    *,
    is_new: bool = False,
  ) -> None:
    """Insert or update a node, preserving non-null existing values.

    `is_new` marks a true insert — the caller has already read the row, and
    cursor.rowcount cannot tell (ON CONFLICT DO UPDATE reports 1 on the
    UPDATE branch too). Only true inserts advance the prune counter.
    """
    with self._lock:
      with self.conn:
        self.conn.execute(
          """INSERT INTO nodes
             (node_id, short_name, long_name, hardware, role, last_seen,
              battery_level, voltage, snr, rssi, latitude, longitude, altitude,
              temperature, humidity, pressure, channel_util, air_util_tx,
              uptime_seconds, hops_away, via_mqtt, has_public_key, lux, iaq,
              gas_resistance)
             VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                     ?, ?, ?, ?, ?, ?)
             ON CONFLICT(node_id) DO UPDATE SET
             short_name = COALESCE(excluded.short_name, short_name),
             long_name = COALESCE(excluded.long_name, long_name),
             hardware = COALESCE(excluded.hardware, hardware),
             role = COALESCE(excluded.role, role),
             last_seen = excluded.last_seen,
             battery_level = COALESCE(excluded.battery_level, battery_level),
             voltage = COALESCE(excluded.voltage, voltage),
             snr = COALESCE(excluded.snr, snr),
             rssi = COALESCE(excluded.rssi, rssi),
             latitude = COALESCE(excluded.latitude, latitude),
             longitude = COALESCE(excluded.longitude, longitude),
             altitude = COALESCE(excluded.altitude, altitude),
             temperature = COALESCE(excluded.temperature, temperature),
             humidity = COALESCE(excluded.humidity, humidity),
             pressure = COALESCE(excluded.pressure, pressure),
             channel_util = COALESCE(excluded.channel_util, channel_util),
             air_util_tx = COALESCE(excluded.air_util_tx, air_util_tx),
             uptime_seconds = COALESCE(excluded.uptime_seconds, uptime_seconds),
             hops_away = COALESCE(excluded.hops_away, hops_away),
             via_mqtt = COALESCE(excluded.via_mqtt, via_mqtt),
             has_public_key = COALESCE(excluded.has_public_key, has_public_key),
             lux = COALESCE(excluded.lux, lux),
             iaq = COALESCE(excluded.iaq, iaq),
             gas_resistance = COALESCE(excluded.gas_resistance, gas_resistance)
          """,
          (
            node_id, short_name, long_name, hardware, role, last_seen,
            battery_level, voltage, snr, rssi, latitude, longitude, altitude,
            temperature, humidity, pressure, channel_util, air_util_tx,
            uptime_seconds, hops_away, via_mqtt, has_public_key, lux, iaq,
            gas_resistance,
          ),
        )

      if is_new:
        self._node_insert_count += 1
        if self._node_insert_count >= self._prune_interval:
          self.prune_stale_nodes()
          self._node_insert_count = 0




  # The two prune methods below take `self._lock` even though their only callers
  # — insert_message and insert_direct_message — already hold it. The lock is an
  # RLock precisely so that is free, and taking it here is what makes each of
  # these correct read on its own terms rather than correct because of a caller
  # it does not name. `prune_stale_nodes` is public and has always taken it; the
  # rule is now the same for all three, and a `with self.conn:` transaction can
  # no longer be opened on this connection by an unlocked path.


  def _prune_messages(self) -> None:
    """Delete channel messages beyond MAX_MESSAGES limit."""
    max_messages = Config.get("MAX_MESSAGES")

    with self._lock:
      # The DELETE below re-sorts the whole table to usually remove nothing;
      # an index-served COUNT decides first whether there is anything to do.
      count = self.conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
      if count <= max_messages:
        return

      with self.conn:
        deleted = self.conn.execute(
          """DELETE FROM messages
             WHERE id NOT IN (
                 SELECT id FROM messages
                 ORDER BY rx_time DESC
                 LIMIT ?
             )""",
          (max_messages,),
        ).rowcount

    if deleted:
      noun = "Message" if deleted == 1 else "Messages"
      logging.info("%d %s pruned", deleted, noun)




  def _prune_direct_messages(self) -> None:
    """Delete direct messages beyond MAX_DIRECT_MESSAGES limit."""
    max_dm = Config.get("MAX_DIRECT_MESSAGES")

    with self._lock:
      count = self.conn.execute("SELECT COUNT(*) FROM direct_messages").fetchone()[0]
      if count <= max_dm:
        return

      with self.conn:
        deleted = self.conn.execute(
          """DELETE FROM direct_messages
             WHERE id NOT IN (
                 SELECT id FROM direct_messages
                 ORDER BY rx_time DESC
                 LIMIT ?
             )""",
          (max_dm,),
        ).rowcount

    if deleted:
      noun = "Direct message" if deleted == 1 else "Direct messages"
      logging.info("%d %s pruned", deleted, noun)




  def prune_stale_nodes(self) -> None:
    """Delete nodes not seen within NODE_PRUNE_DAYS."""
    cutoff = int(time.time()) - (Config.get("NODE_PRUNE_DAYS") * 86400)
    with self._lock, self.conn:
      deleted = self.conn.execute("DELETE FROM nodes WHERE last_seen < ?", (cutoff,)).rowcount

      if deleted:
        noun = "Node" if deleted == 1 else "Nodes"
        logging.info("%d %s pruned", deleted, noun)




  def close(self) -> None:
    with self._lock:
      if self.conn is None:
        return
      self.conn.close()
      # A closed connection object is still truthy, so the ingest guard that
      # tests `getattr(storage, "conn", None)` would never trip on it. Leave
      # None behind so shutdown reads as shutdown.
      self.conn = None
