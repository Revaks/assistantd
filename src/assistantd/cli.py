import argparse
import json
import socket
from .daemon import endpoint


def main():
    parser = argparse.ArgumentParser(prog='assistant')
    sub = parser.add_subparsers(required=True,dest='method')
    sub.add_parser('list')
    sub.add_parser('audit')
    at = sub.add_parser('at')
    at.add_argument('at', help='ISO 8601 timestamp with UTC offset')
    at.add_argument('text')
    add = sub.add_parser('add')
    add.add_argument('after')
    add.add_argument('text')
    for name in ('done','cancel','snooze'):
        p = sub.add_parser(name)
        p.add_argument('id', type=int)
        if name == 'snooze':
            p.add_argument('after')
    args = vars(parser.parse_args())
    if args['method'] == 'at':
        args['method'] = 'add'
    request = dict(jsonrpc='2.0',id=1,method=args.pop('method'),params=args)
    try:
        with socket.socket(socket.AF_UNIX) as s:
            s.settimeout(5)
            s.connect(str(endpoint()))
            s.sendall(json.dumps(request).encode()+b'\n')
            reply = json.loads(s.makefile('rb').readline())
    except (OSError, ValueError, KeyError):
        parser.error('assistantd unavailable')
    if 'error' in reply:
        parser.error(reply['error']['message'])
    print(json.dumps(reply['result'],ensure_ascii=False,indent=2))


if __name__ == '__main__':
    main()
