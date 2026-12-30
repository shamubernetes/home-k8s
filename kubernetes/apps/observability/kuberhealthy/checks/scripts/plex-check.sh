#!/bin/sh
set -e

# Verify KH_REPORTING_URL is set (injected by Kuberhealthy)
if [ -z "$${KH_REPORTING_URL}" ]; then
  echo "ERROR: KH_REPORTING_URL is not set"
  exit 1
fi

report_ok() {
  curl -sf --connect-timeout 5 --max-time 15 -X POST -H "Content-Type: application/json" \
    -d '{"Errors":[],"OK":true}' \
    "$${KH_REPORTING_URL}"
}

report_fail() {
  msg="$${1}"
  curl -sf --connect-timeout 5 --max-time 15 -X POST -H "Content-Type: application/json" \
    -d "{\"Errors\":[\"$${msg}\"],\"OK\":false}" \
    "$${KH_REPORTING_URL}"
}

# Check if we're in the maintenance window (5:00-7:00 AM ET)
CURRENT_HOUR=$(date +%H)
if [ "$${CURRENT_HOUR}" = "05" ] || [ "$${CURRENT_HOUR}" = "06" ]; then
  echo "OK: Maintenance window (05:00-07:00 AM ET) - allowing upgrades"
  report_ok
  exit 0
fi

# Fail closed when the Tautulli API key is missing
if [ -z "$${TAUTULLI_API_KEY}" ]; then
  echo "FAIL: TAUTULLI_API_KEY is not set - blocking upgrades"
  report_fail "TAUTULLI_API_KEY is not set"
  exit 0
fi

# Query Tautulli for active streams without exposing TAUTULLI_API_KEY in argv
if ! RESPONSE=$(
  printf 'url = "http://tautulli.observability.svc.cluster.local/api/v2"\nget\ndata-urlencode = "cmd=get_activity"\ndata-urlencode = "apikey=%s"\n' "$${TAUTULLI_API_KEY}" \
    | curl -sf --connect-timeout 5 --max-time 15 -K -
); then
  echo "FAIL: Failed to query Tautulli API - blocking upgrades"
  report_fail "Failed to query Tautulli API"
  exit 0
fi

# Strictly parse JSON and extract .response.data.stream_count (fail closed on any error)
if ! STREAM_COUNT=$(printf '%s' "$${RESPONSE}" | awk '
function fail() {
  exit 1
}
function skip_ws() {
  while (p <= n && substr(s, p, 1) ~ /[ \t\r\n]/) {
    p++
  }
}
function parse_string(   out, ch, esc) {
  if (substr(s, p, 1) != "\"") {
    fail()
  }
  p++
  out = ""
  while (p <= n) {
    ch = substr(s, p, 1)
    if (ch == "\"") {
      p++
      return out
    }
    if (ch == "\\") {
      p++
      if (p > n) {
        fail()
      }
      esc = substr(s, p, 1)
      if (esc == "\"" || esc == "\\" || esc == "/" || esc == "b" || esc == "f" || esc == "n" || esc == "r" || esc == "t") {
        out = out esc
        p++
      } else if (esc == "u") {
        if (substr(s, p + 1, 4) !~ /^[0-9a-fA-F][0-9a-fA-F][0-9a-fA-F][0-9a-fA-F]$/) {
          fail()
        }
        out = out substr(s, p, 5)
        p += 5
      } else {
        fail()
      }
    } else if (ch ~ /[\001-\037]/) {
      fail()
    } else {
      out = out ch
      p++
    }
  }
  fail()
}
function parse_number(   val) {
  if (match(substr(s, p), /^-?(0|[1-9][0-9]*)(\.[0-9]+)?([eE][+-]?[0-9]+)?/) != 1) {
    fail()
  }
  val = substr(s, p, RLENGTH)
  p += RLENGTH
  return val
}
function parse_array() {
  p++
  skip_ws()
  if (substr(s, p, 1) == "]") {
    p++
    return
  }
  while (1) {
    parse_value("")
    skip_ws()
    if (substr(s, p, 1) == ",") {
      p++
    } else if (substr(s, p, 1) == "]") {
      p++
      return
    } else {
      fail()
    }
  }
}
function parse_object(path,   key, child_path) {
  p++
  skip_ws()
  if (substr(s, p, 1) == "}") {
    p++
    return
  }
  while (1) {
    skip_ws()
    key = parse_string()
    skip_ws()
    if (substr(s, p, 1) != ":") {
      fail()
    }
    p++
    if (path == "" || path == ".response" || path == ".response.data") {
      child_path = path "." key
    } else {
      child_path = ""
    }
    parse_value(child_path)
    skip_ws()
    if (substr(s, p, 1) == ",") {
      p++
    } else if (substr(s, p, 1) == "}") {
      p++
      return
    } else {
      fail()
    }
  }
}
function parse_value(path,   c, val) {
  skip_ws()
  if (p > n) {
    fail()
  }
  c = substr(s, p, 1)
  if (c == "{") {
    if (path == ".response.data.stream_count" || path == ".response.result") {
      fail()
    }
    parse_object(path)
  } else if (c == "[") {
    if (path == ".response.data.stream_count" || path == ".response.result") {
      fail()
    }
    parse_array()
  } else if (c == "\"") {
    val = parse_string()
    if (path == ".response.data.stream_count") {
      has_stream_count = 1
      stream_count = val
    } else if (path == ".response.result") {
      has_result = 1
      result_val = val
    }
  } else if (c == "-" || (c >= "0" && c <= "9")) {
    val = parse_number()
    if (path == ".response.data.stream_count") {
      has_stream_count = 1
      stream_count = val
    } else if (path == ".response.result") {
      fail()
    }
  } else if (substr(s, p, 4) == "true") {
    if (path == ".response.data.stream_count" || path == ".response.result") {
      fail()
    }
    p += 4
  } else if (substr(s, p, 5) == "false") {
    if (path == ".response.data.stream_count" || path == ".response.result") {
      fail()
    }
    p += 5
  } else if (substr(s, p, 4) == "null") {
    if (path == ".response.data.stream_count" || path == ".response.result") {
      fail()
    }
    p += 4
  } else {
    fail()
  }
}
{
  s = (NR == 1 ? $0 : s "\n" $0)
}
END {
  n = length(s)
  p = 1
  skip_ws()
  if (substr(s, p, 1) != "{") {
    fail()
  }
  parse_object("")
  skip_ws()
  if (p <= n) {
    fail()
  }
  if (has_result && result_val != "success") {
    fail()
  }
  if (!has_stream_count || stream_count !~ /^(0|[1-9][0-9]*)$/) {
    fail()
  }
  print stream_count
}
'); then
  echo "FAIL: Invalid or unparseable Tautulli API response - blocking upgrades"
  report_fail "Invalid or unparseable Tautulli API response"
  exit 0
fi

if [ "$${STREAM_COUNT}" = "0" ]; then
  echo "OK: No active Plex streams (count: 0)"
  report_ok
else
  echo "FAIL: $${STREAM_COUNT} active Plex stream(s) detected - blocking upgrades"
  report_fail "$${STREAM_COUNT} active Plex stream(s) detected"
fi
