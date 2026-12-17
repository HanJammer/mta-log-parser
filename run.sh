#!/usr/bin/env bash
################################################################
#                                                              #
#              Production runner script for:                   #
#                                                              #
#                  Postfix Log Parser                          #
#            (C) 2019 Privex Inc.   GNU AGPL v3                #
#                                                              #
#      Privex Site: https://www.privex.io/                     #
#                                                              #
#      Github Repo: https://github.com/Privex/postfix-parser   #
#                                                              #
################################################################

if [ -t 1 ]; then
    BOLD="$(tput bold)" RED="$(tput setaf 1)" GREEN="$(tput setaf 2)" YELLOW="$(tput setaf 3)" BLUE="$(tput setaf 4)"
    MAGENTA="$(tput setaf 5)" CYAN="$(tput setaf 6)" WHITE="$(tput setaf 7)" RESET="$(tput sgr0)"
else
    BOLD="" RED="" GREEN="" YELLOW="" BLUE=""
    MAGENTA="" CYAN="" WHITE="" RESET=""
fi

export PATH="${HOME}/.local/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:${PATH}"

# easy coloured messages function
# written by @someguy123
function msg () {
    # usage: msg [color] message
    if [[ "$#" -eq 0 ]]; then echo ""; return; fi;
    if [[ "$#" -eq 1 ]]; then
        echo -e "$1"
        return
    fi

    ts="no"
    if [[ "$#" -gt 2 ]] && [[ "$1" == "ts" ]]; then
        ts="yes"
        shift
    fi
    if [[ "$#" -gt 2 ]] && [[ "$1" == "bold" ]]; then
        echo -n "${BOLD}"
        shift
    fi
    [[ "$ts" == "yes" ]] && _msg="[$(date +'%Y-%m-%d %H:%M:%S %Z')] ${@:2}" || _msg="${@:2}"

    case "$1" in
        bold) echo -e "${BOLD}${_msg}${RESET}";;
        [Bb]*) echo -e "${BLUE}${_msg}${RESET}";;
        [Yy]*) echo -e "${YELLOW}${_msg}${RESET}";;
        [Rr]*) echo -e "${RED}${_msg}${RESET}";;
        [Gg]*) echo -e "${GREEN}${_msg}${RESET}";;
        * ) echo -e "${_msg}";;
    esac
}



######
# Directory where the script is located, so we can source files regardless of where PWD is
######

DIR="$( cd "$( dirname "${BASH_SOURCE[0]}" )" && pwd )"

cd "$DIR"

[[ -f .env ]] && source .env || msg yellow " >> Warning: No .env file found."

# Override these defaults inside of `.env`
: ${HOST='127.0.0.1'}
: ${PORT='8487'}
: ${GU_WORKERS='10'}    # Number of Gunicorn worker processes

# Log import loop of "prod": every PARSE_INTERVAL minutes (default 1, 0 = off, e.g. when a host cron job imports).
# It takes the same lock (/tmp/lck_mlp) as the documented host cron line, so the two never run at the same time.
PARSE_LOCK=/tmp/lck_mlp
PARSE_INTERVAL="${PARSE_INTERVAL//[[:space:]]/}"
if [[ -z "$PARSE_INTERVAL" ]]; then
    PARSE_INTERVAL=1
elif [[ "$PARSE_INTERVAL" =~ ^[0-9]{1,6}$ ]]; then
    PARSE_INTERVAL=$((10#$PARSE_INTERVAL))
else
    msg yellow " >> Warning: invalid PARSE_INTERVAL '${PARSE_INTERVAL}' (whole minutes expected) - using 1"
    PARSE_INTERVAL=1
fi

function parse_loop () {
    local period=$((PARSE_INTERVAL * 60)) start rc rest
    local lock_cmd=(flock -n -E 75 "$PARSE_LOCK")
    if ! command -v flock > /dev/null; then
        msg ts yellow "Import loop: 'flock' is not installed - imports run without the lock"
        lock_cmd=()
    fi
    msg ts green "Import loop started: importing the mail log every ${PARSE_INTERVAL} minute(s)"
    while true; do
        start=$(date +%s)
        "${lock_cmd[@]}" python3 manage.py parse
        rc=$?
        if [[ $rc -eq 75 ]]; then
            msg ts yellow "Import loop: another import is still running - skipped this run"
        elif [[ $rc -ne 0 ]]; then
            msg ts red "Import loop: the import failed (exit code ${rc}) - trying again in ${PARSE_INTERVAL} minute(s)"
        fi
        rest=$((start + period - $(date +%s)))
        (( rest > 0 )) && sleep "$rest"
    done
}

case "$1" in
    dev*)
        QUART_APP=wsgi QUART_ENV=development python3 manage.py runserver --host "${HOST}" --port "${PORT}"
        ;;
    ''|prod*)
        if (( PARSE_INTERVAL > 0 )); then
            parse_loop &
        fi
        exec hypercorn -b "${HOST}:${PORT}" -w "$GU_WORKERS" wsgi
        ;;
    cron|import|parse*)
        python3 manage.py parse
        ;;
    ldaptest)
        shift
        python3 manage.py ldaptest "$@"
        ;;
    exotest)
        shift
        python3 manage.py exotest "$@"
        ;;
    entratest)
        shift
        python3 manage.py entratest "$@"
        ;;
    settings)
        shift
        python3 manage.py settings "$@"
        ;;
    *)
        echo "Runner script for MTA Log Parser"
        echo ""
        msg bold red "Unknown command.\n"
        msg bold green "MTA Log Parser - (C) 2022"
        msg bold green "    Source: https://github.com/drlight17/mta-log-parser\n"
        msg green "Available run.sh commands:\n"
        msg yellow "\t dev - Start the Flask development server - UNSAFE FOR PRODUCTION"
        msg yellow "\t prod - Start the production Hypercorn server and the import loop (every PARSE_INTERVAL minutes, 0 = off)"
        msg yellow "\t parse - Parse and import the mail log once (also: cron)"
        msg yellow "\t ldaptest <login> - Check the LDAP login of one user step by step"
        msg yellow "\t exotest [tenant] - Check the Exchange Online tenants (sign-in, last hour of message trace)"
        msg yellow "\t entratest [upn] - Check the Microsoft Entra ID sign-in (endpoints, Graph permissions, groups, one user's role)"
        msg yellow "\t settings list | settings set KEY=value... | settings reset KEY... | settings reset --all - Values set in the administration panel"
        msg
        ;;
esac
