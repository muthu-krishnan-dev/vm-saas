#!/usr/bin/env python3
import yaml, sys
from pathlib import Path
p=Path(__file__).resolve().parents[1]/'inventory/hosts.yml'
d=yaml.safe_load(p.read_text())
children=d['all']['children']
for g in ['compute_nodes','ansible_runners','management_nodes','all_servers']:
    assert g in children, g
hosts=children['compute_nodes']['hosts']
for h in ['worker_mgmt','quick_forest','brave_galaxy','sleepy_crane','warm_brook','vm_lin']:
    assert h in hosts, h
print('PASS inventory structure')
