from contextlib import contextmanager
from pathlib import Path
import sqlite3


SCHEMA = SCHEMA_VERSION = 2
SCHEMA_PATH = Path(__file__).with_name('schema.sql')


def initialize(connection):
    connection.execute('PRAGMA journal_mode=WAL').fetchone()
    existing = connection.execute('PRAGMA user_version').fetchone()[0]
    if existing > SCHEMA_VERSION:
        raise RuntimeError(f'Unsupported catalog schema {existing}; expected {SCHEMA_VERSION}')
    if existing < SCHEMA_VERSION:
        connection.executescript(SCHEMA_PATH.read_text(encoding='utf-8'))
    if existing == 1:
        # 旧台账只有每请求一行的当前回执：把它补登为不可变归档的
        # attempt=1，保证升级后同号复核仍能锚定原归档回执。
        connection.execute('''INSERT OR IGNORE INTO served_receipts
            (owner,request_id,attempt,input_stamp,edition,signal_head,question,response,trace,written_at)
            SELECT owner,request_id,1,input_stamp,edition,signal_head,question,response,NULL,0
            FROM served_requests''')
        connection.commit()



class Store:
    def __init__(self, filename):
        self.file = Path(filename).resolve()
        self.file.parent.mkdir(parents=True,exist_ok=True)
        self.location = self.file.as_uri()
        with self.connection() as base:
            initialize(base)

    @contextmanager
    def connection(self):
        session = sqlite3.connect(self.location,uri=True,timeout=8)
        try:
            session.execute('PRAGMA busy_timeout=8000')
            session.row_factory = sqlite3.Row
            yield session
        finally:
            session.close()

    @contextmanager
    def transaction(self, *, write=False):
        commands = {True:'BEGIN IMMEDIATE',False:'BEGIN DEFERRED'}
        with self.connection() as connection, connection:
            connection.execute(commands[write])
            yield connection

    def healthy(self):
        with self.connection() as session:
            settings = session.execute('PRAGMA journal_mode').fetchone()
            reading = session.execute('SELECT active AS version FROM serving_head').fetchone()
            return {'ready':settings is not None and reading is not None,
                    'storage':str(settings[0]),'edition':reading['version']}
