# Shared shell environment; source this file instead of running it.
REPO_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd) || return 1
export REPO_DIR

# Personal, git-ignored overrides such as TD_EXT_PAN_ID.
if [[ -f "$REPO_DIR/script/env.local.sh" ]]; then
    source "$REPO_DIR/script/env.local.sh" || return 1
fi

# Keep an active environment, such as the devcontainer's; otherwise use .venv.
venv=${VIRTUAL_ENV:-}
if [[ -z $venv || ! -f $venv/bin/activate ]]; then
    venv=$REPO_DIR/.venv
fi
. "$venv/bin/activate" || return 1
unset venv

export TD_DATA_DIR="${TD_DATA_DIR:-$REPO_DIR/data}"
if [[ -n ${TD_EXT_PAN_ID:-} ]]; then
    export TD_EXT_PAN_ID
    export TD_NET="extpan:$TD_EXT_PAN_ID"
fi

source "$REPO_DIR/script/td_cmd.sh"
