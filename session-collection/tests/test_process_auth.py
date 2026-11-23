"""process_auth 测试：netstat 解析与端口提取。"""

from __future__ import annotations

from app.process_auth import _parse_listening_pids, agent_port

NETSTAT_SAMPLE = """
活动连接

  协议  本地地址          外部地址        状态           PID
  TCP    127.0.0.1:4096         0.0.0.0:0              LISTENING       21572
  TCP    127.0.0.1:4096         127.0.0.1:52599        ESTABLISHED     21572
  TCP    0.0.0.0:4096           0.0.0.0:0              LISTENING       999
  TCP    192.168.1.3:63017      120.233.254.165:8081   TIME_WAIT       1076
  TCP    127.0.0.1:63584        127.0.0.1:4096         ESTABLISHED     22708
  UDP    127.0.0.1:4096         *:*                                    1234
"""


def test_parse_listening_pids_matches_port_and_state_only():
    assert _parse_listening_pids(NETSTAT_SAMPLE, 4096) == [21572, 999]


def test_parse_listening_pids_empty_for_unknown_port():
    assert _parse_listening_pids(NETSTAT_SAMPLE, 8080) == []


def test_agent_port_extracts_from_url():
    assert agent_port("http://127.0.0.1:4096") == 4096
    assert agent_port("http://127.0.0.1") == 80
    assert agent_port("https://agent.example.com") == 443
