#!/usr/bin/env python3
"""

Copyright::
    +===================================================+
    |                 © 2019 Privex Inc.                |
    |               https://www.privex.io               |
    +===================================================+
    |                                                   |
    |        Postfix Log Parser / Web UI                |
    |                                                   |
    |        Core Developer(s):                         |
    |                                                   |
    |          (+)  Chris (@someguy123) [Privex]        |
    |                                                   |
    +===================================================+

"""
import argparse
import asyncio
import textwrap

from privex.helpers import ErrHelpParser

help_text = textwrap.dedent('''\

    Commands:

        runserver         - Run the Quart dev server (DO NOT USE IN PRODUCTION. USE Hypercorn)
        parse             - Parse the mail log and import it into the DB
        ldaptest <login>  - Check the LDAP configuration step by step for one login (asks for the password)
        exotest [tenant]  - Check the Exchange Online tenants: configuration, sign-in, the last hour of message trace

''')

parser = ErrHelpParser(
    description='MTA Log Parser',
    formatter_class=argparse.RawDescriptionHelpFormatter,
    epilog=help_text
)


subparser = parser.add_subparsers()


def runserver(opt):
    from mlp.webui import app

    app.run(
        host=opt.host,
        port=opt.port,
        debug=app.config.get('DEBUG', False)
    )


def runldaptest(opt):
    import getpass
    import logging
    import sys
    from mlp import auth
    logging.disable(logging.CRITICAL)   # the steps are printed; keep the log lines out of the way
    password = '' if opt.no_password else getpass.getpass(f'Password for {opt.login} (Enter = skip the user bind): ')
    sys.exit(0 if auth.ldap_diagnose(opt.login, password) else 1)


def runexotest(opt):
    import sys
    from mlp import exchange_online
    sys.exit(0 if exchange_online.check(opt.tenant) else 1)


def runparse(opt):
    from mlp.main import main
    asyncio.run(main())


p_run = subparser.add_parser('runserver', description='Run Quart dev server (DO NOT USE IN PRODUCTION. USE Hypercorn)')
p_run.add_argument('--port', help='Port to listen on', default=5222, type=int)
p_run.add_argument('--host', help='IP/Hostname to listen on', default='127.0.0.1')
p_run.set_defaults(func=runserver)

p_ldap = subparser.add_parser('ldaptest', description='Check the LDAP login of one user step by step')
p_ldap.add_argument('login', help='Login as the user would type it')
p_ldap.add_argument('--no-password', action='store_true', help='Only bind the service account and search')
p_ldap.set_defaults(func=runldaptest)

p_exo = subparser.add_parser('exotest', description='Check the Exchange Online tenants (EXCHANGE_ONLINE_CONFIG)')
p_exo.add_argument('tenant', nargs='?', help='Name of one tenant (default: all)')
p_exo.set_defaults(func=runexotest)

p_parse = subparser.add_parser('parse', description='Parse the mail log and import it into the DB')
p_parse.set_defaults(func=runparse)

args = parser.parse_args()

if 'func' in args:
    args.func(args)
else:
    parser.print_help()

