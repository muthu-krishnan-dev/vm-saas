#!/usr/bin/env python3
import argparse, hashlib, json, os, subprocess, sys, tarfile, tempfile, uuid, datetime, pathlib

ITEMS = {
    "vault-pass": {"dest": "secrets/vault-pass", "mode": 0o600},
    "ssh-automation-private-key": {"dest": "secrets/ssh/automation_ed25519", "mode": 0o600},
    "ssh-automation-public-key": {"dest": "secrets/ssh/automation_ed25519.pub", "mode": 0o644},
    "ssh-known-hosts": {"dest": "secrets/ssh/known_hosts", "mode": 0o644},
    "ansible-vault-all": {"dest": "inventory/group_vars/all/vault.yml", "mode": 0o600},
}

def sha256(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()

def age_decrypt(cipher: bytes, identity: str) -> bytes:
    p = subprocess.run(['age','-d','-i',identity], input=cipher, capture_output=True)
    if p.returncode != 0:
        raise SystemExit('age decrypt failed (check identity/passphrase)')
    return p.stdout

def main():
    ap = argparse.ArgumentParser(description="Restore infra secrets from encrypted offline export or Neon snapshot.")
    ap.add_argument('--identity', required=True, help='Path to age identity file (kept outside git)')
    ap.add_argument('--source', choices=['export','neon'], required=True)
    ap.add_argument('--export-file', help='Path to *.tar.age export')
    ap.add_argument('--snapshot-label', default=None, help='Neon snapshot label (default: latest)')
    ap.add_argument('--db-url-env', default='NEON_DATABASE_URL')
    ap.add_argument('--dest-root', default='.')
    ap.add_argument('--dry-run', action='store_true')
    ap.add_argument('--force', action='store_true', help='Overwrite existing files')
    args = ap.parse_args()

    root = pathlib.Path(args.dest_root)
    payloads = {}
    manifest = None

    if args.source == 'export':
        if not args.export_file:
            raise SystemExit('--export-file required for --source export')
        export = pathlib.Path(args.export_file).read_bytes()
        tar_bytes = age_decrypt(export, args.identity)
        with tempfile.TemporaryDirectory() as td:
            tpath = pathlib.Path(td)/'bundle.tar'
            tpath.write_bytes(tar_bytes)
            with tarfile.open(tpath) as tf:
                tf.extractall(td, filter='data')
            manifest = json.loads(age_decrypt((pathlib.Path(td)/'manifest.json.age').read_bytes(), args.identity))
            for name in ITEMS:
                cipher = (pathlib.Path(td)/'items'/f'{name}.age').read_bytes()
                meta = json.loads((pathlib.Path(td)/'items'/f'{name}.meta.json').read_bytes())
                if sha256(cipher) != meta['ciphertext_sha256']:
                    raise SystemExit(f'checksum mismatch for {name}')
                payloads[name] = {'cipher': cipher, 'meta': meta}
    else:
        url = os.environ.get(args.db_url_env)
        if not url:
            raise SystemExit(f'missing env {args.db_url_env}')
        import psycopg
        with psycopg.connect(url) as conn:
            with conn.cursor() as cur:
                if args.snapshot_label:
                    cur.execute("SELECT snapshot_id,label,git_commit,encrypted_manifest FROM infra_secrets.backup_snapshots WHERE label=%s ORDER BY created_at DESC LIMIT 1", (args.snapshot_label,))
                else:
                    cur.execute("SELECT snapshot_id,label,git_commit,encrypted_manifest FROM infra_secrets.backup_snapshots ORDER BY created_at DESC LIMIT 1")
                row = cur.fetchone()
                if not row: raise SystemExit('snapshot not found')
                snap_id,label,git_commit,enc_manifest = row
                manifest = json.loads(age_decrypt(bytes(enc_manifest), args.identity))
                cur.execute("""SELECT bi.item_name, sv.encrypted_payload, sv.ciphertext_sha256, sv.plaintext_size_bytes
                               FROM infra_secrets.backup_items bi JOIN infra_secrets.secret_versions sv ON sv.version_id=bi.secret_version_id
                               WHERE bi.snapshot_id=%s""", (snap_id,))
                for name,cipher,sha,size in cur.fetchall():
                    cipher=bytes(cipher)
                    if sha256(cipher) != sha: raise SystemExit(f'checksum mismatch for {name}')
                    payloads[name] = {'cipher': cipher, 'meta': {'ciphertext_sha256': sha, 'plaintext_size': size}}
                cur.execute("INSERT INTO infra_secrets.access_audit(actor,action,snapshot_id,success,details) VALUES (current_user,'restore_fetch',%s,true,%s::jsonb)", (snap_id, json.dumps({'label':label,'items':sorted(payloads.keys())})))
            conn.commit()

    planned = []
    for name, spec in ITEMS.items():
        if name not in payloads:
            raise SystemExit(f'missing item in snapshot: {name}')
        plain = age_decrypt(payloads[name]['cipher'], args.identity)
        if 'plaintext_size' in payloads[name]['meta'] and len(plain) != payloads[name]['meta']['plaintext_size']:
            raise SystemExit(f'plaintext size mismatch for {name}')
        dest = root / spec['dest']
        if dest.exists() and not args.force:
            raise SystemExit(f'refusing to overwrite existing file: {dest} (use --force)')
        planned.append({'name':name,'dest':str(dest),'mode':oct(spec['mode']),'bytes':len(plain)})
        if not args.dry_run:
            dest.parent.mkdir(parents=True, exist_ok=True)
            tmp = dest.with_suffix(dest.suffix + '.tmp')
            tmp.write_bytes(plain)
            os.chmod(tmp, spec['mode'])
            tmp.replace(dest)
            os.chmod(dest, spec['mode'])

    print(json.dumps({'ok':True,'dry_run':args.dry_run,'source':args.source,'label':(manifest or {}).get('label'),'items':planned}, indent=2))

if __name__ == '__main__':
    main()
