#!/usr/bin/env bash
set +x
set -Eeuo pipefail
umask 077

REPO=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
HELPER="$REPO/installer/config.py"
BASE=/opt/server-confs
DRY_RUN=false
TARGET_OS=
STAGE=
CURRENT=
BACKUP=
POLICY_FILE=/usr/sbin/policy-rc.d
POLICY_ACTIVE=false
POLICY_CONTENT=$'#!/bin/sh\nexit 101'
COLOR=
RESET=
declare -a SELECTED=() RESULTS=()

say() { printf '%s[%s]%s %s\n' "$COLOR" "$1" "$RESET" "$2"; }
report_progress() {
  [[ -z $BACKUP ]] || say '!' "Configuration recovery: python3 $HELPER restore $BACKUP (see README)." >&2
  if ((${#RESULTS[@]})); then printf '  %s\n' "${RESULTS[@]}" >&2; fi
}
die() {
  say '!' "$1" >&2
  report_progress
  exit 1
}
ask() {
  printf '[?] %s ' "$1" >&2
  IFS= read -r REPLY || die 'Input closed. nothing else will be applied.'
}
confirm() {
  ask "$1 [y/N]"
  [[ $REPLY == y || $REPLY == Y ]]
}
cleanup() {
  if $POLICY_ACTIVE; then clear_package_policy; fi
  if [[ -n $STAGE && -d $STAGE ]]; then rm -rf -- "$STAGE"; fi
}
clear_package_policy() {
  if [[ -f $POLICY_FILE && ! -L $POLICY_FILE && $(<"$POLICY_FILE") == "$POLICY_CONTENT" ]]; then
    rm -- "$POLICY_FILE"
    POLICY_ACTIVE=false
  else
    say '!' "Package startup policy changed unexpectedly. Inspect $POLICY_FILE manually; it was not removed." >&2
    return 1
  fi
}
install_debian_packages() {
  [[ ! -e $POLICY_FILE && ! -L $POLICY_FILE ]] || die 'Existing policy-rc.d found. Preserve your policy and install the required packages manually, then rerun.'
  apt-get update
  POLICY_ACTIVE=true
  if ! (
    set -o noclobber
    printf '%s\n' "$POLICY_CONTENT" >"$POLICY_FILE"
  ); then
    POLICY_ACTIVE=false
    die 'Could not create the temporary package startup policy.'
  fi
  chmod 755 "$POLICY_FILE"
  apt-get install -y "$@"
  clear_package_policy
}
failed() {
  local code=$?
  trap - ERR
  say '!' "Stopped during ${CURRENT:-preflight}. exit status $code. No automatic database rollback." >&2
  say '!' 'Earlier completed components remain running. Review the failure before rerunning.' >&2
  report_progress
  exit "$code"
}
trap cleanup EXIT
trap failed ERR
trap 'say "!" "Cancelled. Completed changes remain; see README for recovery." >&2; report_progress; exit 130' INT TERM HUP

help_text() {
  cat <<'EOF'
server setup
Usage: ./setup.sh [--dry-run] [--os alpine|debian] [--help]

Alpine: Caddy + CrowdSec, website, Immich, Zitadel, Zipline, Vaultwarden
Debian: Caddy edge proxy, Gatus

--dry-run   read only dry run
--os        select install os
--help      help
EOF
}

detect_os() {
  local file=${1:-/etc/os-release} line id=
  [[ -r $file ]] || return 1
  while IFS= read -r line || [[ -n $line ]]; do
    case $line in ID=*)
      id=${line#ID=}
      id=${id#\"}
      id=${id%\"}
      id=${id#\'}
      id=${id%\'}
      ;;
    esac
  done <"$file"
  case $id in alpine | debian) printf '%s\n' "$id" ;; *) return 1 ;; esac
}

component_source() {
  case "$TARGET_OS:$1" in
  alpine:immich) printf '%s\n' "$REPO/alpine/immich-app" ;;
  alpine:vaultwarden) printf '%s\n' "$REPO/alpine/vw" ;;
  alpine:caddy | alpine:zitadel | alpine:zipline | debian:gatus | debian:caddy) printf '%s\n' "$REPO/$TARGET_OS/$1" ;;
  alpine:website) printf '%s\n' "$REPO/alpine/init.d" ;;
  *) return 1 ;;
  esac
}

choose_components() {
  local -a choices numbers
  local item index
  if [[ $TARGET_OS == alpine ]]; then
    choices=(caddy website immich zitadel zipline vaultwarden)
    say '*' 'Alpine: applications behind the Debian edge. Caddy includes CrowdSec.'
  else
    choices=(caddy gatus)
    say '*' 'Debian: public edge proxy and status page.'
  fi
  for index in "${!choices[@]}"; do
    printf '  [%s] %s\n' "$((index + 1))" "${choices[$index]}"
  done
  ask 'Components (space-separated numbers, or q to leave):'
  [[ $REPLY != q ]] || exit 0
  [[ $REPLY =~ ^[1-6](\ [1-6])*$ ]] || die 'Use the menu numbers, separated by one space.'
  read -r -a numbers <<<"$REPLY"
  for item in "${numbers[@]}"; do
    index=$((item - 1))
    [[ -n ${choices[$index]:-} ]] || die 'That component is not available on this host.'
    if [[ " ${SELECTED[*]} " != *" ${choices[$index]} "* ]]; then SELECTED+=("${choices[$index]}"); fi
  done
}

quiet() {
  if ! "$@" 9>&- >/dev/null 2>&1; then
    say '!' 'Command failed. Output was suppressed because service diagnostics can include credentials.' >&2
    say '!' 'Check package availability, private service logs and the README troubleshooting steps.' >&2
    return 1
  fi
}

python_prerequisite() {
  command -v python3 >/dev/null || {
    confirm 'Install Python 3 from the configured OS package repositories?' || die 'Python 3 is required.'
    if [[ $TARGET_OS == alpine ]]; then apk add python3; else
      apt-get update
      apt-get install -y python3
    fi
  }
  python3 -c 'import sys; sys.exit(sys.version_info < (3, 9))' || die 'Python >= 3.9 is required.'
}

packages() {
  local component needs_docker=false
  for component in "${SELECTED[@]}"; do
    [[ $component == website || ($component == caddy && $TARGET_OS == debian) ]] || needs_docker=true
  done
  if $needs_docker; then
    if ! command -v docker >/dev/null || ! docker compose version >/dev/null 2>&1; then
      confirm 'Install Docker and Compose from the configured OS package repositories? Debian package service startup will be temporarily disabled.' || die 'Docker with Compose is required.'
      if [[ $TARGET_OS == alpine ]]; then
        apk add docker docker-cli-compose
      else
        install_debian_packages docker.io docker-compose-v2
      fi
    fi
    python3 "$HELPER" compose-version "$(docker compose version --short)" || die 'Compose >= 2.30 is required. Install a current packaged Compose plugin, then rerun.'
    if ! docker info >/dev/null 2>&1; then
      confirm 'Enable and start Docker? Published ports from existing containers may become active.' || die 'Docker must be running.'
      enable_service docker
    fi
    docker info >/dev/null 2>&1 || die 'Cannot reach Docker.'
    if [[ $TARGET_OS == alpine ]]; then
      quiet rc-update add docker default
    elif [[ -d /run/systemd/system ]]; then
      quiet systemctl enable docker
    else
      quiet update-rc.d docker defaults
    fi
  fi
  if [[ $TARGET_OS == debian && " ${SELECTED[*]} " == *' caddy '* ]]; then
    if ! command -v caddy >/dev/null; then
      confirm 'Install Caddy from the configured Debian repositories with package service startup temporarily disabled?' || die 'Caddy is required.'
      install_debian_packages caddy
    fi
    id caddy >/dev/null 2>&1 || die 'The packaged caddy account is required.'
  fi
}

enable_service() {
  if [[ $TARGET_OS == alpine ]]; then
    quiet rc-update add "$1" default
    quiet rc-service "$1" start
    quiet rc-service "$1" status
  elif [[ -d /run/systemd/system ]] && command -v systemctl >/dev/null; then
    quiet systemctl enable --now "$1"
    quiet systemctl is-active --quiet "$1"
  else
    command -v update-rc.d >/dev/null && command -v service >/dev/null || die 'Debian needs systemd or SysV service tools.'
    quiet update-rc.d "$1" defaults
    quiet service "$1" start
    quiet service "$1" status
  fi
}

compose() {
  local directory=$1
  shift
  env -i PATH="$PATH" HOME=/root docker compose --env-file /dev/null --project-directory "$directory" -f "$directory/compose.json" "$@"
}

setting() {
  local key=$1 label=$2 kind=$3 default=${4:-} sensitive=${5:-false} value=
  if python3 "$HELPER" has "$STAGE/settings.json" "$key"; then
    if $sensitive; then
      say '+' "$label already exists; keeping it. Existing credentials are never displayed."
      return
    fi
    default=$(python3 "$HELPER" get "$STAGE/settings.json" "$key")
  fi
  while :; do
    if $sensitive; then
      [[ -t 0 ]] || die 'Secrets require a terminal. Do not pipe passwords into setup.sh.'
      printf '[?] %s (hidden): ' "$label" >&2
      IFS= read -r -s value || die 'Secret input interrupted.'
      printf '\n' >&2
    else
      ask "$label${default:+ [$default]}:"
      value=${REPLY:-$default}
    fi
    if printf '%s' "$value" | python3 "$HELPER" set "$STAGE/settings.json" "$key" "$kind"; then break; fi
    say '!' "Invalid $label. Try again; the value was not printed."
  done
  unset value
}

configure() {
  local component=$1
  case $component in
  caddy)
    setting domain 'Base DNS domain' domain vacpro.fyi
    if [[ $TARGET_OS == debian ]]; then
      setting alpine_ip 'Alpine private IPv4 address' private_ip
      setting bind_ip 'Local IPv4 listener address (loopback until ready)' ip 127.0.0.1
      say '!' 'A public listener requires deliberate DNS, firewall and TLS setup. HTTP XP browsing stays available.'
    else
      setting edge_ip 'Exact Debian proxy source IPv4 (as seen by Alpine Caddy)' private_ip
      setting bind_ip 'Local private IPv4 for port 80 (loopback until ready)' private_ip 127.0.0.1
      setting routes 'Proxy routes (comma-separated: website,immich,zitadel,zipline)' routes website,immich,zitadel,zipline
      setting website_ip 'Bun host IPv4 reachable from Docker' private_ip 172.17.0.1
      setting crowdsec_key 'CrowdSec bouncer API key (32+ alphanumeric characters)' api_key '' true
      say '!' 'The bouncer key is registered through CrowdSec container initialization. Keep it when restoring CrowdSec data.'
    fi
    ;;
  website)
    setting checkout 'Existing website checkout (absolute path; no .env files)' path
    setting bun 'Existing Bun executable (absolute path, >= 1.4.3)' path
    setting bind_ip 'Bun private listener IPv4 (reachable from Docker Caddy)' private_ip 172.17.0.1
    setting proxy_ip 'Exact Alpine Caddy container source IPv4 (never the whole subnet)' private_ip
    setting upload_token 'File stash owner token (32+ characters)' token '' true
    say '!' 'The website runs as the existing checkout owner. Only select a checkout you trust.'
    ;;
  immich)
    setting version 'Immich image version' version release
    setting uploads 'Existing media directory (absolute path)' path
    setting database 'Existing database directory (absolute path)' path
    setting db_password 'Immich database password' password '' true
    ;;
  zitadel)
    setting domain 'Base DNS domain (Zitadel uses zita.<domain>)' domain vacpro.fyi
    setting admin_user 'Initial administrator username' identifier user1
    setting admin_email 'Initial administrator email' email
    setting admin_password 'Initial administrator password (upper, lower, digit, symbol; 12+)' admin_password '' true
    setting db_password 'Zitadel PostgreSQL password' password '' true
    setting masterkey 'Zitadel master key (exactly 32 ASCII characters)' masterkey '' true
    say '!' 'First-instance settings only apply to a fresh database. Save the master key with your database backups.'
    ;;
  zipline)
    setting db_password 'Zipline PostgreSQL password' password '' true
    setting core_secret 'Zipline CORE_SECRET (32+ characters)' token '' true
    ;;
  vaultwarden)
    setting domain 'Base DNS domain (Vaultwarden uses vw.<domain>)' domain vacpro.fyi
    setting db_password 'Vaultwarden PostgreSQL password' password '' true
    setting admin_token 'Vaultwarden admin token (32+ characters)' token '' true
    say '!' 'Vaultwarden stays on 127.0.0.1:6769. There is no Vaultwarden route in the source Caddyfiles.'
    ;;
  gatus) setting domain 'Base DNS domain to monitor' domain vacpro.fyi ;;
  esac
}

render() {
  local source
  source=$(component_source "$CURRENT")
  if [[ $CURRENT == website || ($CURRENT == caddy && $TARGET_OS == debian) ]]; then
    python3 "$HELPER" render "$REPO" "$TARGET_OS" "$CURRENT" "$STAGE"
  else
    if ! env -i PATH="$PATH" HOME=/root docker compose --env-file /dev/null -f "$source/docker-compose.yml" config \
      --no-interpolate --no-env-resolution --no-path-resolution --format json >"$STAGE/source.json" 2>/dev/null; then
      die 'Cannot parse the source Compose file. Check its syntax and your Compose version.'
    fi
    python3 "$HELPER" render "$REPO" "$TARGET_OS" "$CURRENT" "$STAGE"
    rm -- "$STAGE/source.json"
  fi
}

networks() {
  local network names
  names=$(python3 "$HELPER" networks "$STAGE/compose.json")
  while IFS= read -r network; do
    [[ -n $network ]] || continue
    if ! docker network inspect "$network" >/dev/null 2>&1; then quiet docker network create "$network"; fi
  done <<<"$names"
}

validate() {
  if [[ $CURRENT == website ]]; then
    python3 "$HELPER" website-check "$STAGE/settings.json"
  elif [[ $CURRENT == caddy && $TARGET_OS == debian ]]; then
    quiet caddy validate --config "$STAGE/Caddyfile" --adapter caddyfile
  else
    quiet compose "$STAGE" config --quiet
    networks
    if [[ $CURRENT == caddy ]]; then
      say '>' 'Building Caddy with the existing CrowdSec and rate-limit plugins.'
      quiet compose "$STAGE" build caddy
      quiet compose "$STAGE" run --rm --no-deps caddy caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile
    fi
  fi
}

activate() {
  local dest=$1
  if [[ $CURRENT == website ]]; then
    quiet rc-update add moxiuweb default
    if rc-service moxiuweb status >/dev/null 2>&1; then quiet rc-service moxiuweb restart; else quiet rc-service moxiuweb start; fi
    quiet rc-service moxiuweb status
    python3 "$HELPER" website-health "$dest/settings.json"
  elif [[ $CURRENT == caddy && $TARGET_OS == debian ]]; then
    if [[ -d /run/systemd/system ]]; then
      quiet systemctl enable caddy
      if systemctl is-active --quiet caddy; then quiet systemctl reload caddy; else quiet systemctl start caddy; fi
      quiet systemctl is-active --quiet caddy
    else
      quiet update-rc.d caddy defaults
      if service caddy status >/dev/null 2>&1; then quiet service caddy reload; else quiet service caddy start; fi
      quiet service caddy status
    fi
  else
    quiet compose "$dest" up -d --wait --wait-timeout 240
    compose "$dest" ps --all --format json | python3 "$HELPER" health "$dest/compose.json"
  fi
}

deploy_component() {
  local component=$1 dest="$BASE/$TARGET_OS/$1" mode=configure
  CURRENT=$component
  BACKUP=
  if [[ -e $dest ]]; then
    say '*' "$component already has a deployment directory."
    ask '[1] Skip [2] Redeploy existing files [3] Reconfigure (credentials kept):'
    case $REPLY in
    1 | '')
      RESULTS+=("$component: skipped")
      return
      ;;
    2) mode=redeploy ;;
    3) say '!' 'Replacing generated files requires a backup. Database credentials and master keys cannot be rotated here.' ;;
    *) die 'Choose 1, 2 or 3.' ;;
    esac
  fi
  STAGE=$(mktemp -d "$BASE/.staging.XXXXXXXX")
  if [[ -f $dest/settings.json ]]; then python3 "$HELPER" reuse "$dest/settings.json" "$STAGE/settings.json"; fi
  if [[ $mode == redeploy ]]; then
    python3 "$HELPER" stage-existing "$dest" "$STAGE"
  else
    configure "$component"
    render
  fi
  confirm "Install $component? Generated files, including manually edited secret files, will be replaced after validation using the saved settings. Existing files will be backed up." || {
    RESULTS+=("$component: cancelled")
    cleanup
    STAGE=
    return
  }
  say '+' "Validating $component. secrets stay off the screen."
  validate
  BACKUP=$(python3 "$HELPER" install "$STAGE" "$dest" "$TARGET_OS" "$component")
  say '+' "Configuration backup: $BACKUP"
  say '>' "Activating $component and checking service status."
  activate "$dest"
  RESULTS+=("$component: running (still check the public route)")
  cleanup
  STAGE=
}

main() {
  local detected= component
  ((BASH_VERSINFO[0] > 4 || (BASH_VERSINFO[0] == 4 && BASH_VERSINFO[1] >= 4))) || die 'Bash >= 4.4 is required.'
  while (($#)); do
    case $1 in
    --help | -h)
      help_text
      return
      ;;
    --dry-run) DRY_RUN=true ;;
    --os)
      (($# >= 2)) || die '--os needs alpine or debian.'
      TARGET_OS=$2
      shift
      ;;
    *) die "Unknown option: $1. Try --help." ;;
    esac
    shift
  done
  [[ -z $TARGET_OS || $TARGET_OS == alpine || $TARGET_OS == debian ]] || die 'Supported host roles: alpine, debian.'
  if [[ -t 1 && -z ${NO_COLOR:-} && ${TERM:-dumb} != dumb ]]; then
    COLOR=$'\033[35m'
    RESET=$'\033[0m'
  fi
  printf '  .-------------------.\n  | server-dots setup |\n  '\''-------------------'\''\nserver dots installer ig. :p\n\n'
  detected=$(detect_os) || detected=wtf_is_this_gng
  if [[ -z $TARGET_OS ]]; then
    say '*' "Detected: $detected"
    printf '  [1] alpine Linux\n  [2] debian Linux\n'
    ask 'Host role (q to leave):'
    case $REPLY in 1) TARGET_OS=alpine ;; 2) TARGET_OS=debian ;; q) return ;; *) die 'Choose 1 or 2.' ;; esac
  fi
  choose_components
  say '*' "Plan: $TARGET_OS / ${SELECTED[*]}"
  for component in "${SELECTED[@]}"; do
    say '>' "$(component_source "$component") -> $BASE/$TARGET_OS/$component"
  done
  say '>' 'Check packages and service manager; ask settings and hidden secrets; render privately; validate; back up; activate; verify.'
  say '>' 'Applications use loopback or private bindings. Debian Caddy also installs /etc/caddy/Caddyfile; website installs /etc/init.d/moxiuweb.'
  say '!' 'Configure the private link, firewall and DNS yourself. No firewall rules or public exposure are created by this installer.'
  if $DRY_RUN; then
    say '*' 'Dry run done. No files, secrets, packages, Docker calls or services touched.'
    return
  fi
  [[ $detected == "$TARGET_OS" ]] || die "Selected $TARGET_OS but detected $detected. Use --dry-run to inspect another host role."
  ((EUID == 0)) || die 'Run as root on the target server.'
  command -v flock >/dev/null || die 'Install util-linux (flock) before running setup.'
  if [[ $TARGET_OS == alpine ]]; then
    command -v rc-service >/dev/null && command -v rc-update >/dev/null || die 'Alpine needs OpenRC.'
  elif [[ ! -d /run/systemd/system ]]; then
    command -v service >/dev/null && command -v update-rc.d >/dev/null || die 'Debian needs systemd or SysV.'
  fi
  confirm 'Continue with this plan? Package and network changes can remain if a later step fails.' || return
  python_prerequisite
  python3 "$HELPER" prepare "$BASE"
  python3 "$HELPER" check-lock "$BASE/.installer.lock"
  exec 9>"$BASE/.installer.lock"
  flock -n 9 || die 'Another installer is already running.'
  packages
  for component in "${SELECTED[@]}"; do
    say '*' "Deploying $component"
    deploy_component "$component"
  done
  say '*' 'Deployment summary'
  printf '  %s\n' "${RESULTS[@]}"
  say '*' 'Manual bits: firewall/private link, DNS/TLS, initial app accounts, SMTP/OIDC, and route checks. See README.'
  say '+' 'arigato i guess. keep those backups. :p'
}

if [[ ${BASH_SOURCE[0]} == "$0" ]]; then main "$@"; fi
