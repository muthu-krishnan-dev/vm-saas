#!/usr/bin/env python3
import argparse, hashlib, json, os, subprocess, sys, tarfile, tempfile, uuid, datetime, pathlib
import psycopg

DEFAULT_ITEMS = [
    ("vault-pass", "secrets/vault-pass", "Ansible Vault password file"),
    ("ssh-automation-private-key", "secrets/ssh/automation_ed25519", "SSH private key for Ansible/controller access"),
    ("ssh-automation-public-key", "secrets/ssh/automation_ed25519.pub", "SSH public key for Ansible/controller access"),
    ("ssh-known-hosts", "secrets/ssh/known_hosts", "Pinned SSH known_hosts for managed nodes"),
    ("ansible-vault-all", "inventory/group_vars/all/vault.yml", "Encrypted Ansible Vault variables (gitignored)"),
]

def sha256(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()

def age_encrypt(data: bytes, recipients: list[str]) -> bytes:
    cmd = ["age"]
    for r in recipients:
        cmd += ["-r", r]
    p = subprocess.run(cmd, input=data, capture_output=True, check=True)
    return p.stdout

def load_recipients(path: str) -> list[str]:
    recs = []
    for line in pathlib.Path(path).read_text().splitlines():
        line=line.strip()
        if line and not line.startswith('#'):
            recs.append(line)
    if not recs:
        raise SystemExit(f"no recipients in {path}")
    return recs

def main():
    ap = argparse.ArgumentParser(description="Encrypt infra secrets client-side and store ciphertext in Neon + optional offline export.")
    ap.add_argument('--db-url-env', default='NEON_DATABASE_URL')
    ap.add_argument('--recipients-file', default='secrets/age/recipients.txt')
    ap.add_argument('--label', default=None)
    ap.add_argument('--source-host', default=os.uname().nodename)
    ap.add_argument('--git-commit', default='')
    ap.add_argument('--offline-export-dir', default='state/secret-exports')
    ap.add_argument('--no-db', action='store_true')
    ap.add_argument('--dry-run', action='store_true')
    args = ap.parse_args()

    recipients = load_recipients(args.recipients_file)
    label = args.label or f"infra-secrets-{datetime.datetime.utcnow().strftime('%Y%m%dT%H%M%SZ')}"
    items = []
    for name, path, purpose in DEFAULT_ITEMS:
        p = pathlib.Path(path)
        if not p.exists():
            raise SystemExit(f"missing required file: {path}")
        data = p.read_bytes()
        cipher = age_encrypt(data, recipients)
        items.append({
            'name': name, 'path': path, 'purpose': purpose,
            'plaintext_size': len(data), 'ciphertext': cipher,
            'ciphertext_sha256': sha256(cipher), 'mode': oct(p.stat().st_mode & 0o777),
        })

    manifest = {
        'label': label,
        'created_at': datetime.datetime.utcnow().isoformat() + 'Z',
        'source_host': args.source_host,
        'git_commit': args.git_commit,
        'recipients': recipients,
        'items': [{k:v for k,v in i.items() if k!='ciphertext'} for i in items],
    }
    manifest_bytes = json.dumps(manifest, indent=2).encode()
    manifest_cipher = age_encrypt(manifest_bytes, recipients)

    if args.dry_run:
        print(json.dumps({'dry_run': True, 'label': label, 'items': [i['name'] for i in items], 'recipients_count': len(recipients)}, indent=2))
        return

    os.makedirs(args.offline_export_dir, mode=0o700, exist_ok=True)
    os.chmod(args.offline_export_dir, 0o700)
    export_path = pathlib.Path(args.offline_export_dir) / f"{label}.tar"
    with tarfile.open(export_path, 'w') as tf:
        def add_bytes(name, data):
            import io
            ti = tarfile.TarInfo(name)
            ti.size = len(data)
            ti.mode = 0o600
            tf.addfile(ti, io.BytesIO(data))
        add_bytes('manifest.json.age', manifest_cipher)
        for it in items:
            add_bytes(f"items/{it['name']}.age", it['ciphertext'])
            add_bytes(f"items/{it['name']}.meta.json", json.dumps({k:v for k,v in it.items() if k!='ciphertext'}).encode())
    os.chmod(export_path, 0o600)
    # encrypt the whole tar too
    tar_cipher = age_encrypt(export_path.read_bytes(), recipients)
    export_age = export_path.with_suffix('.tar.age')
    export_age.write_bytes(tar_cipher)
    os.chmod(export_age, 0o600)
    export_path.unlink()

    db_result = None
    if not args.no_db:
        url = os.environ.get(args.db_url_env)
        if not url:
            raise SystemExit(f"missing env {args.db_url_env}")
        with psycopg.connect(url) as conn:
            with conn.cursor() as cur:
                snapshot_id = str(uuid.uuid4())
                cur.execute("""
                    INSERT INTO infra_secrets.backup_snapshots(snapshot_id,label,source_host,git_commit,manifest_sha256,encrypted_manifest)
                    VALUES (%s,%s,%s,%s,%s,%s)
                """, (snapshot_id, label, args.source_host, args.git_commit or None, sha256(manifest_cipher), psycopg.Binary(manifest_cipher)))
                for it in items:
                    cur.execute("SELECT secret_id FROM infra_secrets.secret_metadata WHERE name=%s", (it['name'],))
                    row = cur.fetchone()
                    if row:
                        secret_id = row[0]
                    else:
                        secret_id = str(uuid.uuid4())
                        cur.execute("""
                            INSERT INTO infra_secrets.secret_metadata(secret_id,name,purpose,source_path,required_for_dr)
                            VALUES (%s,%s,%s,%s,true)
                        """, (secret_id, it['name'], it['purpose'], it['path']))
                    cur.execute("SELECT COALESCE(MAX(version_num),0)+1 FROM infra_secrets.secret_versions WHERE secret_id=%s", (secret_id,))
                    version_num = cur.fetchone()[0]
                    version_id = str(uuid.uuid4())
                    cur.execute("""
                        INSERT INTO infra_secrets.secret_versions(version_id,secret_id,version_num,encrypted_payload,payload_format,recipients,ciphertext_sha256,plaintext_size_bytes,notes)
                        VALUES (%s,%s,%s,%s,'age-v1',%s::jsonb,%s,%s,%s)
                    """, (version_id, secret_id, version_num, psycopg.Binary(it['ciphertext']), json.dumps(recipients), it['ciphertext_sha256'], it['plaintext_size'], f'snapshot:{label}'))
                    item_id = str(uuid.uuid4())
                    cur.execute("""
                        INSERT INTO infra_secrets.backup_items(item_id,snapshot_id,secret_version_id,item_name,ciphertext_sha256,size_bytes)
                        VALUES (%s,%s,%s,%s,%s,%s)
                    """, (item_id, snapshot_id, version_id, it['name'], it['ciphertext_sha256'], len(it['ciphertext'])))
                cur.execute("""
                    INSERT INTO infra_secrets.access_audit(actor,action,snapshot_id,success,details)
                    VALUES (current_user,'backup_insert',%s,true,%s::jsonb)
                """, (snapshot_id, json.dumps({'label':label,'items':[i['name'] for i in items],'offline_export':str(export_age)})))
            conn.commit()
            db_result = {'snapshot_id': snapshot_id, 'items': len(items)}

    print(json.dumps({'ok': True, 'label': label, 'offline_export': str(export_age), 'db': db_result, 'items': [i['name'] for i in items], 'recipients_count': len(recipients)}, indent=2))

if __name__ == '__main__':
    main()
