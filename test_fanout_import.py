#!/usr/bin/env python3
"""Quick test of FanOutTelemetry module."""

from src.orchestrator.fanout.telemetry import FanOutTelemetry
import json

t = FanOutTelemetry(
    agent_count=2,
    per_agent_duration_ms={'agent-1': 100.5, 'agent-2': 200.5},
    wave_count=1,
    total_phase_duration_ms=300.0,
    merge_duration_ms=50.0
)

log_dict = t.to_log_dict()
print('✓ FanOutTelemetry created and to_log_dict() works')

json_str = json.dumps(log_dict)
print('✓ JSON serialization successful')

parsed = json.loads(json_str)
restored = FanOutTelemetry.from_dict(parsed)
print('✓ JSON deserialization successful')

assert t == restored
print('✓ Round-trip equality verified')
print('✓ All checks passed!')
