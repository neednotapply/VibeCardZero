# tty1 is the Cardputer's own screen: open the vibe launcher there after logging in.
# Ctrl+C (or Shell in its menu) leaves it for this shell; `vibe` or holding Esc brings it back.
# `exit` logs out, and tty1 logs straight back in to the launcher (see /usr/local/sbin/vibe-getty).
# It starts at the first prompt (PROMPT_COMMAND), after ~/.profile and ~/.bashrc have set up
# PATH and the rest, so apps started from it get the full login environment.
#
# Holding Esc (Home) at this shell: `czero-ctl home` (czero.home) stops the command running in
# front, writes "<this shell's pid> <time>" to /run/czero/home-shell and interrupts the prompt.
# The fresh prompt runs __vibe_home, which opens the launcher.
if [ -n "${BASH_VERSION:-}" ] && [ -z "${VIBE_STARTED:-}" ] && [ "$(tty 2>/dev/null)" = /dev/tty1 ]; then
    export VIBE_STARTED=1     # once per login: not again in nested shells
    __vibe_open() {
        trap : INT            # Ctrl+C closes the launcher; this shell just carries on
        vibe
        trap - INT
        # The launcher hands over from the boot banner (czero.splash) once its first screen is
        # drawn. If it ended before that, show this shell rather than the banner.
        [ "$(cat /sys/class/tty/tty0/active 2>/dev/null)" = tty8 ] && chvt 1 2>/dev/null
        echo "Type vibe, or hold Esc, to open the launcher again."
    }
    __vibe_autostart() {
        PROMPT_COMMAND=${PROMPT_COMMAND/__vibe_autostart;/}
        __vibe_open
    }
    __vibe_home_seen=
    __vibe_home() {
        local pid when
        read -r pid when < /run/czero/home-shell 2>/dev/null || return 0
        [ "$pid" = "$$" ] && [ "$when" != "$__vibe_home_seen" ] || return 0
        __vibe_home_seen=$when
        [ $(( ${EPOCHSECONDS:-0} - when )) -lt 30 ] || return 0    # not a stale request
        __vibe_open
    }
    PROMPT_COMMAND="__vibe_autostart;__vibe_home;${PROMPT_COMMAND:-}"
fi
