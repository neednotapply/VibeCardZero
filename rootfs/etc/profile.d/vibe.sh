# tty1 is the Cardputer's own screen: open the vibe launcher there after logging in.
# Ctrl+C (or Shell in its menu) leaves it for this shell and `vibe` brings it back. `exit` logs
# out, and tty1 logs straight back in to the launcher (see /usr/local/sbin/vibe-getty).
# It starts at the first prompt (PROMPT_COMMAND), after ~/.profile and ~/.bashrc have set up
# PATH and the rest, so apps started from it get the full login environment.
if [ -n "${BASH_VERSION:-}" ] && [ -z "${VIBE_STARTED:-}" ] && [ "$(tty 2>/dev/null)" = /dev/tty1 ]; then
    export VIBE_STARTED=1     # once per login: not again in nested shells
    __vibe_autostart() {
        PROMPT_COMMAND=${PROMPT_COMMAND/__vibe_autostart;/}
        trap : INT            # Ctrl+C closes the launcher; this shell just carries on
        vibe
        trap - INT
        echo "Type vibe to open the launcher again."
    }
    PROMPT_COMMAND="__vibe_autostart;${PROMPT_COMMAND:-}"
fi
