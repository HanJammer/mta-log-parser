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
        entratest [upn]   - Check the Microsoft Entra ID sign-in: endpoints, keys, Graph permissions, groups and
                            (with a UPN) the role of one user
        settings list     - Show the settings stored in the administration panel (and where each value comes from)
        settings set KEY=value [KEY=value ...]
                          - Set panel values from the shell, checked like in the panel (alias: change);
                            a secret given as a bare KEY is asked for without echo
        settings reset KEY [KEY ...] | --all
                          - Remove panel values (env / default applies again), e.g. after a lock-out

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


def _panel_settings():
    """Apply the values set in the administration panel (they take precedence over .env)."""
    from mlp.main import apply_panel_settings
    from mlp.core import close_rethink

    async def go():
        try:
            await apply_panel_settings()
        finally:
            await close_rethink()
    asyncio.run(go())


def runldaptest(opt):
    import getpass
    import logging
    import sys
    from mlp import auth
    _panel_settings()
    logging.disable(logging.CRITICAL)   # the steps are printed; keep the log lines out of the way
    password = '' if opt.no_password else getpass.getpass(f'Password for {opt.login} (Enter = skip the user bind): ')
    sys.exit(0 if auth.ldap_diagnose(opt.login, password) else 1)


def runentratest(opt):
    import logging
    import sys
    from mlp import entra
    _panel_settings()
    logging.disable(logging.CRITICAL)   # the steps are printed; keep the log lines out of the way
    sys.exit(0 if entra.diagnose(opt.upn or '') else 1)


def runexotest(opt):
    import sys
    from mlp import exchange_online, exo_tenants
    from mlp.core import close_rethink
    _panel_settings()

    async def panel():
        try:
            return await exo_tenants.load_panel()
        except Exception as e:
            print(f'Cannot read the tenants of the administration panel ({e}) - checking the tenants file only')
            return None, None
        finally:
            await close_rethink()
    tenants, broken = asyncio.run(panel())
    sys.exit(0 if exchange_online.check(opt.tenant, panel=tenants, broken=broken) else 1)


def runsettings(opt):
    import sys
    from mlp import config_store
    from mlp.core import close_rethink

    async def go():
        try:
            if opt.action == 'list':
                await config_store.cli_list()
                return True
            if opt.action in ('set', 'change'):
                return await config_store.cli_set(opt.keys)
            if not opt.keys and not opt.all:
                print('Name the settings to reset, or --all')
                return False
            return await config_store.cli_reset([k.upper() for k in opt.keys], opt.all)
        finally:
            await close_rethink()
    sys.exit(0 if asyncio.run(go()) else 1)


def runparse(opt):
    from mlp.main import main
    asyncio.run(main())


p_settings = subparser.add_parser('settings', description='List, set or reset the values of the administration panel')
p_settings.add_argument('action', choices=('list', 'set', 'change', 'reset'))
p_settings.add_argument('keys', nargs='*', help='set: KEY=value pairs (a bare secret KEY is asked for); reset: KEY names')
p_settings.add_argument('--all', action='store_true', help='reset every panel value')
p_settings.set_defaults(func=runsettings)

p_run = subparser.add_parser('runserver', description='Run Quart dev server (DO NOT USE IN PRODUCTION. USE Hypercorn)')
p_run.add_argument('--port', help='Port to listen on', default=5222, type=int)
p_run.add_argument('--host', help='IP/Hostname to listen on', default='127.0.0.1')
p_run.set_defaults(func=runserver)

p_ldap = subparser.add_parser('ldaptest', description='Check the LDAP login of one user step by step')
p_ldap.add_argument('login', help='Login as the user would type it')
p_ldap.add_argument('--no-password', action='store_true', help='Only bind the service account and search')
p_ldap.set_defaults(func=runldaptest)

p_exo = subparser.add_parser('exotest', description='Check the Exchange Online tenants (administration panel and EXCHANGE_ONLINE_CONFIG)')
p_exo.add_argument('tenant', nargs='?', help='Name of one tenant (default: all)')
p_exo.set_defaults(func=runexotest)

p_entra = subparser.add_parser('entratest', description='Check the Microsoft Entra ID sign-in step by step')
p_entra.add_argument('upn', nargs='?', help='User principal name (or object ID) of one user, e.g. jdoe@example.com')
p_entra.set_defaults(func=runentratest)

p_parse = subparser.add_parser('parse', description='Parse the mail log and import it into the DB')
p_parse.set_defaults(func=runparse)

args = parser.parse_args()

if 'func' in args:
    args.func(args)
else:
    parser.print_help()

