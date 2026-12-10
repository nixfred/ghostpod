# ghostpod session shell — runs as user `pi` inside a session container
[ -z "$PS1" ] && return

export TERM=xterm-256color
export PATH="$HOME/.local/bin:$PATH"
export HISTSIZE=1000
export HISTFILESIZE=0   # no shell history written to disk

# Coloured prompt
PS1='\[\e[1;32m\]\u@\h\[\e[0m\]:\[\e[1;34m\]\w\[\e[0m\]\$ '

# Common aliases
alias ls='ls --color=auto'
alias ll='ls -lah --color=auto'
alias la='ls -A --color=auto'
alias grep='grep --color=auto'
alias fgrep='fgrep --color=auto'
alias egrep='egrep --color=auto'

# Standard bash completion (git, flags, paths, etc.)
if [ -r /usr/share/bash-completion/bash_completion ]; then
    . /usr/share/bash-completion/bash_completion
fi

# List configured SSH hosts from ~/.ssh/config (ignoring wildcards/patterns)
hosts() {
    if [ ! -r "$HOME/.ssh/config" ]; then
        echo "No ~/.ssh/config mounted in this session."
        return 1
    fi
    awk '
        tolower($1) == "host" {
            for (i = 2; i <= NF; i++) {
                if ($i !~ /[*?!]/ && $i !~ /\./) print $i
            }
        }
    ' "$HOME/.ssh/config" | sort -u | awk '{ printf "%-14s%s", $1, (NR % 3 == 0 ? "\n" : "") } END { if (NR % 3 != 0) printf "\n" }'
}

# Tab-complete SSH host aliases from ~/.ssh/config for ssh, scp, sftp, rsync, keep
_ghostpod_ssh_hosts() {
    local cur="${COMP_WORDS[COMP_CWORD]}"
    [ -r "$HOME/.ssh/config" ] || return 0
    local list
    list=$(awk '
        tolower($1) == "host" {
            for (i = 2; i <= NF; i++) {
                if ($i !~ /[*?!]/) print $i
            }
        }
    ' "$HOME/.ssh/config" | sort -u)
    COMPREPLY=( $(compgen -W "$list" -- "$cur") )
}
complete -F _ghostpod_ssh_hosts ssh sftp keep

# Durable remote shell helper: `keep [host] [session]`
# Attaches to (or creates) a tmux session on a remote host so work outlives
# even a container reap or VM restart.
keep() {
    local host=${1:-${KEEP_DEFAULT_HOST:-gus}} name=${2:-phone}
    ssh -t "$host" "tmux new-session -A -s $(printf '%q' "$name")"
}

# Brief session banner
if [ -n "$PS1" ]; then
    if [ -n "${GHOSTPOD_PERSIST:-}" ] || [ -n "${TMUX:-}" ]; then
        printf '\033[2mghostpod (persistent tmux) — run `hosts` to list SSH targets\033[0m\n'
    else
        printf '\033[2mghostpod (ephemeral) — run `hosts` to list SSH targets, or `keep [host]` for remote tmux\033[0m\n'
    fi
fi
