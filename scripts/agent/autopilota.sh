#!/usr/bin/env bash
exec ~/.claude/skills/ottimizza-claude/kit/autopilota.sh "$(cd "$(dirname "$0")/../.." && pwd -P)" "$@"
