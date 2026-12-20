import asyncio
import fcntl
import json
import os
import signal
import socket
import struct
from datetime import UTC, datetime
from pathlib import Path
from .legacy_store import Store


def endpoint():
    return Path(os.environ['XDG_RUNTIME_DIR']) / 'assistantd/control.sock'


def notify(message):
    target = os.getenv('NOTIFY_SOCKET')
    if target:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
            sock.sendto(message.encode(), target.replace('@', '\0', 1) if target.startswith('@') else target)


async def handle(db, reader, writer):
    try:
        peer = writer.get_extra_info('socket').getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
        if struct.unpack('3i',peer)[1] != os.getuid():
            return
        reply = {'jsonrpc':'2.0', 'id':None}
        try:
            req = json.loads(await asyncio.wait_for(reader.readline(), 5))
            if not isinstance(req, dict) or req.get('jsonrpc') != '2.0':
                raise ValueError()
            reply['id'] = req['id']
            reply['result'] = db.command(req['method'], req.get('params',{}))
        except (ValueError, TypeError, KeyError, OverflowError, RecursionError):
            reply['error'] = {'code':-32602, 'message':'Invalid command, parameters or reminder state'}
        writer.write(json.dumps(reply).encode()+b'\n')
        await writer.drain()
    except (TimeoutError, ConnectionError):
        pass
    finally:
        writer.close()


async def deliver(db):
    while True:
        row = db.next_message()
        if not row:
            await asyncio.sleep(.5)
            continue
        title = 'Пропущено' if row['misfire'] else 'Напоминание'
        try:
            proc = await asyncio.create_subprocess_exec('notify-send','--',title,row['text'])
            try:
                sent = await asyncio.wait_for(proc.wait(), 10) == 0
            except TimeoutError:
                proc.kill()
                await proc.wait()
                sent = False
        except OSError:
            sent = False
        db.finish(row['id'], sent)


async def run():
    if not os.getuid():
        raise SystemExit('Run as a regular user')
    os.umask(0o077)
    path = endpoint()
    state = Path(os.getenv('XDG_STATE_HOME') or Path.home()/'.local/state')/'assistantd'
    for directory in (path.parent,state):
        directory.mkdir(parents=True, exist_ok=True)
        directory.chmod(0o700)
    lock = (state/'daemon.lock').open('a')
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    db = Store(state/'state.db')
    db.reconcile(datetime.now(UTC))
    path.unlink(missing_ok=True)
    server = await asyncio.start_unix_server(lambda r,w: handle(db,r,w), path)
    path.chmod(0o600)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig,stop.set)
    async with server, asyncio.TaskGroup() as tasks:
        sender = tasks.create_task(deliver(db))
        notify('READY=1')
        heartbeat = loop.time()
        try:
            while not stop.is_set():
                db.reconcile(datetime.now(UTC))
                if loop.time() >= heartbeat:
                    notify('WATCHDOG=1')
                    heartbeat = loop.time()+20
                try:
                    await asyncio.wait_for(stop.wait(), .5)
                except TimeoutError:
                    pass
        finally:
            notify('STOPPING=1')
            sender.cancel()
            path.unlink(missing_ok=True)
            db.db.close()


def main():
    asyncio.run(run())


if __name__ == '__main__':
    main()
