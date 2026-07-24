#!/bin/sh
set -eu

fail() {
  printf 'HH cgroup gate: %s\n' "$*" >&2
  exit 1
}

check_daemon() {
  unit=$1
  case "$unit" in
    *[!A-Za-z0-9_.@-]*|*.service.service|*.service?*|[.-]*|"")
      fail "dedicated daemon systemd unit name is invalid"
      ;;
    *.service) ;;
    *) fail "dedicated daemon systemd unit must end in .service" ;;
  esac
  security_options=$(
    docker info --format '{{json .SecurityOptions}}'
  ) || fail "cannot read daemon security options"
  case "$security_options" in
    *'"name=rootless"'*) ;;
    *) fail "dedicated daemon does not report rootless security mode" ;;
  esac

  cgroup_version=$(
    docker info --format '{{.CgroupVersion}}'
  ) || fail "cannot read daemon cgroup version"
  test "$cgroup_version" = 2 ||
    fail "dedicated daemon must report cgroup v2"

  cgroup_driver=$(
    docker info --format '{{.CgroupDriver}}'
  ) || fail "cannot read daemon cgroup driver"
  test "$cgroup_driver" = systemd ||
    fail "dedicated daemon must use the systemd cgroup driver"

  systemctl --user is-active --quiet "$unit" ||
    fail "dedicated daemon systemd unit is not active"
  delegate=$(
    systemctl --user show "$unit" --property=Delegate --value
  ) || fail "cannot read dedicated daemon Delegate property"
  test "$delegate" = yes ||
    fail "dedicated daemon systemd unit must have Delegate=yes"
}

read_effective_limit() {
  container=$1
  file=$2
  docker exec "$container" cat "/sys/fs/cgroup/$file" ||
    fail "cannot read effective $file from browser cgroup"
}

check_browser() {
  container=$1
  expected_memory=$2
  expected_pids=$3
  expected_nano_cpus=$4
  expected_cpu_max=$5

  for expected in "$expected_memory" "$expected_pids" "$expected_nano_cpus"; do
    case "$expected" in
      *[!0-9]*|"") fail "expected browser limits must be numeric" ;;
    esac
  done

  host_config=$(
    docker inspect "$container" --format '{{json .HostConfig}}'
  ) || fail "cannot read browser HostConfig"
  printf '%s\n' "$host_config" | jq -e \
    --argjson memory "$expected_memory" \
    --argjson pids "$expected_pids" \
    --argjson nano_cpus "$expected_nano_cpus" '
      .ReadonlyRootfs == true and
      .Memory == $memory and
      .NanoCpus == $nano_cpus and
      .PidsLimit == $pids and
      (.CapDrop | index("ALL")) != null and
      (.SecurityOpt | index("no-new-privileges")) != null
    ' >/dev/null || fail "browser HostConfig security limits do not match"

  memory_max=$(read_effective_limit "$container" memory.max)
  test "$memory_max" != max ||
    fail "effective memory.max is unbounded"
  test "$memory_max" = "$expected_memory" ||
    fail "effective memory.max does not match $expected_memory"

  pids_max=$(read_effective_limit "$container" pids.max)
  test "$pids_max" != max ||
    fail "effective pids.max is unbounded"
  test "$pids_max" = "$expected_pids" ||
    fail "effective pids.max does not match $expected_pids"

  cpu_max=$(read_effective_limit "$container" cpu.max)
  case "$cpu_max" in
    max|maximum|'max '*) fail "effective cpu.max is unbounded" ;;
  esac
  test "$cpu_max" = "$expected_cpu_max" ||
    fail "effective cpu.max does not match $expected_cpu_max"
}

mode=${1:-}
case "$mode" in
  daemon)
    test "$#" = 2 || fail "usage: $0 daemon SYSTEMD_UNIT"
    check_daemon "$2"
    ;;
  browser)
    test "$#" = 6 ||
      fail "usage: $0 browser CONTAINER MEMORY PIDS NANO_CPUS CPU_MAX"
    check_browser "$2" "$3" "$4" "$5" "$6"
    ;;
  *)
    fail "mode must be daemon or browser"
    ;;
esac
