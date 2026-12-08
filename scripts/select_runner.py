#!/usr/bin/env python3
"""Select an eligible Ansible runner from inventory + host_vars.
No network health probes that wake idle VMs. Decision aid only.
"""
import json, yaml
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]
INV = ROOT / 'inventory' / 'hosts.yml'
HOST_VARS = ROOT / 'inventory' / 'host_vars'

def load_hosts():
    d=yaml.safe_load(INV.read_text())
    hosts={}
    def walk(node):
        if isinstance(node, dict):
            if 'hosts' in node and isinstance(node['hosts'], dict):
                for h,v in node['hosts'].items():
                    hosts.setdefault(h,{})
                    if isinstance(v, dict): hosts[h].update(v)
            for k,v in node.items():
                if k!='hosts': walk(v)
        elif isinstance(node, list):
            for i in node: walk(i)
    walk(d)
    # merge host_vars
    for h in list(hosts.keys()):
        p = HOST_VARS / f'{h}.yml'
        if p.exists():
            hv = yaml.safe_load(p.read_text()) or {}
            # don't overwrite connection keys; merge node block
            for k,v in hv.items():
                if k == 'node' and isinstance(v, dict):
                    hosts[h].setdefault('node',{}).update(v)
                else:
                    hosts[h].setdefault(k,v)
    return hosts

def main():
    hosts=load_hosts()
    eligible=[]
    for name,vars in hosts.items():
        node=(vars or {}).get('node',{}) or {}
        if node.get('ansible_runner_eligible', False) and node.get('enabled', True) and not node.get('maintenance', False):
            eligible.append({
                'host': name,
                'instabox_name': vars.get('instabox_name',''),
                'priority': node.get('scheduling_priority','normal'),
                'always_on_required': (node.get('availability') or {}).get('always_on_required',False),
                'labels': node.get('labels',[]),
            })
    eligible.sort(key=lambda x:(0 if x['host']=='worker_mgmt' else 1, x['host']))
    print(json.dumps({'eligible_runners': eligible, 'count': len(eligible)}, indent=2))

if __name__=='__main__':
    main()
