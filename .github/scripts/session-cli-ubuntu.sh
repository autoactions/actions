#!/usr/bin/env bash
# Optional post-Claim CLI preparation for disposable, interactive Ubuntu Sessions.
set -euo pipefail
umask 077

state="$HOME/.config/session-actions"
profile="$HOME/.bashrc"
# Bash login shells (including interactive SSH) read only the first readable
# login file. Runner images can provide .bash_profile without sourcing .bashrc.
login_profile="$HOME/.profile"
for candidate in "$HOME/.bash_profile" "$HOME/.bash_login" "$HOME/.profile"; do
    if [[ -f "$candidate" && -r "$candidate" ]]; then
        login_profile="$candidate"
        break
    fi
done
npm_prefix="$HOME/.local/session-actions/npm"
rca_env="$state/rca-env.bash"
rca_shell="$state/rca-shell"
begin='# session-actions login begin'
end='# session-actions login end'
rclone_helper="$(dirname "$0")/session_rclone.py"

append_profile_hook() {
    local marker="$1" hook target
    hook=$(cat) || return 1
    for target in "$profile" "$login_profile"; do
        touch "$target" || return 1
        if ! grep -Fxq "$marker" "$target"; then
            printf '\n%s\n' "$hook" >> "$target" || return 1
        fi
    done
}

activate_rclone() {
    rm -f "$state/rclone-env.bash" || return 1
    python3 "$rclone_helper" activate || true
    unset RCLONE_CONFIG_CONTENT
    # Expose only verified executable bytes, even if config is absent.
    if ! python3 "$rclone_helper" verify; then return 0; fi
    mkdir -p "$state" || return 1
    chmod 700 "$state" || return 1
    cat > "$state/rclone-env.bash" <<'PROFILE' || return 1
case ":$PATH:" in
  *":$HOME/.local/session-actions/rclone:"*) ;;
  *) export PATH="$HOME/.local/session-actions/rclone:$PATH" ;;
esac
if [[ -f "$HOME/.config/session-actions/rclone/rclone.conf" ]]; then
  export RCLONE_CONFIG="$HOME/.config/session-actions/rclone/rclone.conf"
fi
PROFILE
    chmod 600 "$state/rclone-env.bash" || return 1
    append_profile_hook '# session-actions rclone begin' <<'PROFILE' || return 1
# session-actions rclone begin
if [ -n "${BASH_VERSION:-}" ] && { [ "${GITHUB_ACTIONS:-}" != true ] || [ "${SESSION_ACTION_RCA:-}" = 1 ] || [ "${SESSION_ACTION_CODE_SERVER:-}" = 1 ]; } && [ -f "$HOME/.config/session-actions/rclone-env.bash" ]; then
  . "$HOME/.config/session-actions/rclone-env.bash"
fi
# session-actions rclone end
PROFILE
}

activate_optional_rclone() {
    if ! activate_rclone; then
        echo 'Optional rclone activation unavailable'
    fi
    unset RCLONE_CONFIG_CONTENT
}


case "${1:-}" in
  install)
    # All tools are optional: a package registry outage must not block the Session.
    if ! command -v cf >/dev/null 2>&1; then
      if command -v node >/dev/null 2>&1 && command -v npm >/dev/null 2>&1 &&
         node -e 'const a=process.versions.node.split(".").map(Number);process.exit((a[0]===22&&a[1]>=23)||(a[0]===24&&a[1]>=22)||(a[0]===26&&a[1]>=12)?0:1)'; then
        mkdir -p "$npm_prefix"
        if timeout 60s npm install --global --prefix "$npm_prefix" --ignore-scripts --no-audit --no-fund cf@1.0.0-rc.1 >/dev/null 2>&1 &&
           "$npm_prefix/bin/cf" --version >/dev/null 2>&1; then
          echo 'Pinned cf CLI installed'
        else
          echo 'Optional cf CLI installation unavailable'
        fi
      else
        echo 'Pinned cf CLI requires newer Node.js; optional installation skipped'
      fi
    fi
    if ! command -v uv >/dev/null 2>&1; then
      if command -v pipx >/dev/null 2>&1 &&
         timeout 60s env PIPX_HOME="$HOME/.local/session-actions/pipx" PIPX_BIN_DIR="$HOME/.local/bin" pipx install 'uv==0.13.7' >/dev/null 2>&1 &&
         "$HOME/.local/bin/uv" --version >/dev/null 2>&1; then
        echo 'Pinned uv installed'
      else
        echo 'Optional uv installation unavailable'
      fi
    fi
    if ! command -v rg >/dev/null 2>&1; then
      if command -v sudo >/dev/null 2>&1 &&
         timeout 35s sudo -n env DEBIAN_FRONTEND=noninteractive apt-get install -y -qq ripgrep >/dev/null 2>&1 &&
         command -v rg >/dev/null 2>&1; then
        echo 'ripgrep installed'
      else
        echo 'Optional ripgrep installation unavailable'
      fi
    fi
    ;;
  activate-rclone)
    activate_optional_rclone
    ;;
  activate)
    activate_optional_rclone
    # A missing identity must not fall back to the ephemeral Runner hostname.
    git config --global user.useConfigOnly true
    if [[ -n "${GIT_USER_NAME:-}" ]]; then
      git config --global user.name "$GIT_USER_NAME"
    else
      git config --global --unset-all user.name >/dev/null 2>&1 || true
    fi
    if [[ -n "${GIT_USER_EMAIL:-}" ]]; then
      git config --global user.email "$GIT_USER_EMAIL"
    else
      git config --global --unset-all user.email >/dev/null 2>&1 || true
    fi

    # Git stores only gh's helper command; never a PAT or credential-store entry.
    if [[ -n "${GH_TOKEN:-}" ]] && command -v gh >/dev/null 2>&1; then
      if ! gh auth setup-git --hostname github.com --force >/dev/null 2>&1; then
        echo 'Optional GitHub Git helper configuration unavailable'
      fi
    fi

    mkdir -p "$state"
    chmod 700 "$state"
    rm -f "$state/credentials.bash"
    if [[ -n "${GH_TOKEN:-}" || -n "${CLOUDFLARE_API_TOKEN:-}" ]]; then
      {
        if [[ -n "${GH_TOKEN:-}" ]]; then printf 'export GH_TOKEN=%q\n' "$GH_TOKEN"; fi
        if [[ -n "${CLOUDFLARE_API_TOKEN:-}" ]]; then
          printf 'export CLOUDFLARE_API_TOKEN=%q\n' "$CLOUDFLARE_API_TOKEN"
          if [[ -n "${CLOUDFLARE_ACCOUNT_ID:-}" ]]; then
            printf 'export CLOUDFLARE_ACCOUNT_ID=%q\n' "$CLOUDFLARE_ACCOUNT_ID"
          fi
        fi
      } > "$state/credentials.bash"
      chmod 600 "$state/credentials.bash"
    fi
    # Only the reviewed Session RCA child receives BASH_ENV; ordinary Actions
    # steps never auto-import Session credentials.
    cat > "$rca_env" <<'PROFILE'
if [[ "${SESSION_ACTION_RCA:-}" == "1" && -f "$HOME/.config/session-actions/credentials.bash" ]]; then
  . "$HOME/.config/session-actions/credentials.bash"
fi
if [[ "${SESSION_ACTION_RCA:-}" == "1" && -f "$HOME/.config/session-actions/rclone-env.bash" ]]; then
  . "$HOME/.config/session-actions/rclone-env.bash"
fi
PROFILE
    chmod 600 "$rca_env"
    # RCA launches this private shell for its first command. The ordinary
    # Bash startup hook can be skipped by the managed command entrypoint.
    # Resolve credentials only inside this short-lived command process.
    cat > "$rca_shell" <<'SHELL'
#!/bin/bash
if [[ $# -ne 2 || "$1" != "-c" ]]; then exit 125; fi
if [[ "${GITHUB_ACTIONS:-}" == true &&
      "${GITHUB_REPOSITORY:-}" == "autoactions/github-actions" &&
      "${SESSION_ACTION_RCA:-}" == "1" &&
      -f "$HOME/.config/session-actions/rca-env.bash" ]]; then
  . "$HOME/.config/session-actions/rca-env.bash"
else
  unset GH_TOKEN CLOUDFLARE_API_TOKEN CLOUDFLARE_ACCOUNT_ID BASH_ENV SESSION_ACTION_RCA RCLONE_CONFIG
fi
exec /bin/bash -c "$2"
SHELL
    chmod 700 "$rca_shell"
    append_profile_hook "$begin" <<'PROFILE'
# session-actions login begin
if [ -n "${BASH_VERSION:-}" ]; then
  if { [ "${GITHUB_ACTIONS:-}" != true ] || [ "${SESSION_ACTION_RCA:-}" = 1 ]; } && [ -f "$HOME/.config/session-actions/credentials.bash" ]; then
    . "$HOME/.config/session-actions/credentials.bash"
  fi
  if [ -x "$HOME/.local/session-actions/npm/bin/cf" ]; then
    case ":$PATH:" in
      *":$HOME/.local/session-actions/npm/bin:"*) ;;
      *) export PATH="$HOME/.local/session-actions/npm/bin:$PATH" ;;
    esac
  fi
fi
# session-actions login end
PROFILE
    echo 'Optional Ubuntu Session CLI activation complete'
    ;;
  cleanup)
    rclone_cleanup_status=0
    # Clean every possible login file in case its precedence changed.
    for target in "$profile" "$HOME/.bash_profile" "$HOME/.bash_login" "$HOME/.profile"; do
      if [[ -f "$target" ]]; then
        sed -i '/^# session-actions login begin$/,/^# session-actions login end$/d; /^# session-actions rclone begin$/,/^# session-actions rclone end$/d' "$target" || rclone_cleanup_status=1
      fi
    done
    rm -f "$state/credentials.bash" "$rca_env" "$rca_shell"
    rm -f "$state/rclone-env.bash" || rclone_cleanup_status=1
    # Token refresh may leave temporary files or old configuration backups.
    rm -rf -- "$state/rclone" || rclone_cleanup_status=1
    if [[ "$rclone_cleanup_status" != 0 ]]; then
      echo 'Optional rclone cleanup incomplete' >&2
      exit 1
    fi
    rmdir "$state" 2>/dev/null || true
    echo 'Ubuntu Session CLI credential material removed'
    ;;
  *)
    echo 'Usage: session-cli-ubuntu.sh install|activate|activate-rclone|cleanup' >&2
    exit 2
    ;;
esac
