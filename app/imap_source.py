"""Read-only IMAP transport. Never STORE/EXPUNGE or log server credentials."""
import hashlib
import json
import ssl
import re
import base64
from contextlib import contextmanager
from datetime import timezone
from imapclient import IMAPClient
from sqlalchemy import select, func
from .migration_models import MigrationMessage


class SourceError(RuntimeError): pass
class AuthenticationError(SourceError): pass
class SourceChanged(SourceError): pass
class ReadError(SourceError): pass

METADATA_FIELDS = ['RFC822.SIZE', 'INTERNALDATE', 'FLAGS']


def safe_response(client, error):
    text = str(error)
    secret = getattr(client, '_archive_secret', '')
    if secret:
        # Redact before truncation, including escaped and base64 representations.
        for value in (secret, repr(secret)[1:-1], base64.b64encode(secret.encode()).decode()):
            text = text.replace(value, '[скрыто]')
    text = re.sub(r'(?i)(password|passwd|token|authorization)\s*[:=]\s*\S+', r'\1=[скрыто]', text)
    text = ''.join(c if c.isprintable() else ' ' for c in text)
    return text[:600] or '(пустой ответ)'


def imap_call(client, command, folder, uids, operation):
    context = f'IMAP {command}; папка: {folder or "—"}; UID: {",".join(map(str, uids)) or "—"}'
    try:
        return operation()
    except (IMAPClient.AbortError, ConnectionError, TimeoutError) as exc:
        raise SourceChanged(context + '; соединение прервано: ' + safe_response(client, exc)) from None
    except IMAPClient.Error as exc:
        raise ReadError(context + '; ответ сервера: ' + safe_response(client, exc)) from None


def select_folder(client, folder):
    return imap_call(client, 'EXAMINE', folder, [], lambda: client.select_folder(folder, readonly=True))


def uid_batches(uids):
    # Bound both UID count and wire length; reserve 160 bytes for tag/fields.
    batch, size = [], 160
    for uid in uids:
        length = len(str(int(uid))) + 1
        if batch and (len(batch) >= 100 or size + length > 1000):
            yield batch
            batch, size = [], 160
        batch.append(uid); size += length
    if batch: yield batch


def metadata_batches(client, folder, uids, checkpoint):
    def fetch(batch):
        checkpoint('Оценка размера: ' + folder + f' (UID {batch[0]}…{batch[-1]}, {len(batch)} шт.)')
        try:
            items = imap_call(client, 'UID FETCH RFC822.SIZE INTERNALDATE FLAGS', folder, batch,
                lambda: client.fetch(batch, METADATA_FIELDS))
        except ReadError:
            if len(batch) == 1: raise
            middle = len(batch) // 2
            yield from fetch(batch[:middle])
            yield from fetch(batch[middle:])
            return
        if set(items) != set(batch):
            missing = sorted(set(batch) - set(items))
            raise SourceChanged(f'IMAP UID FETCH; папка: {folder}; отсутствуют UID: {missing[:100]}. Список писем изменился.')
        yield items
    for batch in uid_batches(uids):
        yield from fetch(batch)


@contextmanager
def connect(job, password):
    client = IMAPClient(job.host, port=job.port, ssl=job.tls == 'ssl',
                        ssl_context=ssl.create_default_context(), timeout=60)
    try:
        if job.tls == 'starttls':
            client.starttls(ssl_context=ssl.create_default_context())
        try:
            client.login(job.account, password)
        except IMAPClient.AbortError:
            raise
        except IMAPClient.Error:
            raise AuthenticationError('Вход IMAP отклонён. Проверьте пароль / пароль приложения.') from None
        client.normalise_times = False
        client._archive_secret = password
        yield client
    finally:
        try: client.logout()
        except Exception:
            try: client.shutdown()
            except Exception: pass  # cleanup must not replace the original diagnostic
        client._archive_secret = ''


def folder_component(value):
    # Escape, rather than replace, to avoid merging distinct source folders.
    out = ''.join(f'%{ord(c):02X}' if c in '%/\\:*?"<>|' or ord(c) < 32 else c for c in value)
    if out in ('', '.', '..'): out = ''.join(f'%{ord(c):02X}' for c in value) or '%00'
    return out


def folders(client):
    listed = imap_call(client, 'LIST', '', [], client.list_folders)
    mapping = {}
    specials = {b'\\sent': 'Sent', b'\\drafts': 'Drafts', b'\\trash': 'Trash', b'\\junk': 'Junk'}
    for flags, delimiter, name in listed:
        if name.upper() == 'INBOX': mapping[name] = 'Inbox'
        for flag in flags:
            if flag.lower() in specials: mapping[name] = specials[flag.lower()]
    result, targets = [], set()
    for flags, delimiter, name in listed:
        if b'\\noselect' in {f.lower() for f in flags}: continue
        delimiter = delimiter.decode() if isinstance(delimiter, bytes) else delimiter
        target = None
        for source in sorted(mapping, key=len, reverse=True):
            if name == source:
                target = mapping[source]; break
            if delimiter and name.startswith(source + delimiter):
                target = mapping[source] + '/' + '/'.join(folder_component(p) for p in name[len(source)+len(delimiter):].split(delimiter))
                break
        if target is None:
            target = '/'.join(folder_component(p) for p in (name.split(delimiter) if delimiter else [name]))
        if target.casefold() in targets:
            target += '-' + hashlib.sha256(name.encode()).hexdigest()[:12]
        targets.add(target.casefold())
        result.append((name, target))
    return result


def scan(db, job, client, checkpoint):
    job.scan_generation += 1
    generation = job.scan_generation
    job.scanned = False
    db.commit()
    summary = []
    for folder, target in folders(client):
        checkpoint('Список писем: ' + folder)
        info = select_folder(client, folder)
        validity = int(info[b'UIDVALIDITY'])
        key = hashlib.sha256(folder.encode()).hexdigest()
        uids = imap_call(client, 'UID SEARCH ALL', folder, [], lambda: client.search(['ALL']))
        summary.append({'source': folder, 'target': target, 'messages': len(uids), 'uidvalidity': validity})
        for items in metadata_batches(client, folder, uids, checkpoint):
            existing = {row.uid: row for row in db.scalars(select(MigrationMessage).where(
                MigrationMessage.migration_id == job.id, MigrationMessage.folder_key == key,
                MigrationMessage.validity == validity, MigrationMessage.uid.in_(list(items))))}
            for uid, data in items.items():
                stamp = data[b'INTERNALDATE']
                if stamp is None or stamp.tzinfo is None:
                    raise SourceError(f'IMAP UID FETCH; папка: {folder}; UID: {uid}; нет даты получения с часовым поясом.')
                row = existing.get(uid)
                if row is None:
                    row = MigrationMessage(migration_id=job.id, folder_key=key, folder=folder,
                        target_folder=target, validity=validity, uid=uid,
                        relative_path=f'{key}/{validity}/{uid}.eml')
                elif row.size != data[b'RFC822.SIZE']:
                    row.sha256 = None
                row.size = int(data[b'RFC822.SIZE'])
                row.received_at = int(stamp.astimezone(timezone.utc).timestamp())
                row.flags = json.dumps([f.decode('ascii', 'replace') for f in data[b'FLAGS']])
                row.target_folder = target
                row.generation = generation
                db.add(row)
            db.commit()
    job.total, job.total_bytes = db.execute(select(func.count(), func.coalesce(func.sum(MigrationMessage.size), 0)).where(
        MigrationMessage.migration_id == job.id, MigrationMessage.generation == generation)).one()
    job.total_bytes = int(job.total_bytes)
    job.scanned = True
    db.commit()
    return summary


def download_message(client, row, destination, checkpoint):
    """Fetch in adaptive 1–8 MiB ranges to bound memory, including large attachments."""
    digest = hashlib.sha256()
    # Each partial belongs to one folder, UIDVALIDITY and UID. r11 partials
    # lack a marker and are deliberately restarted.
    marker = destination.with_suffix('.resume')
    identity = f'{row.validity}:{row.uid}:{row.size}'
    resume = (marker.is_file() and marker.read_text() == identity and destination.is_file()
              and destination.stat().st_size <= row.size)
    offset = 0
    if resume:
        with destination.open('rb') as previous:
            while chunk := previous.read(1024**2):
                digest.update(chunk)
                offset += len(chunk)
    else:
        with destination.open('wb'):
            pass
        marker.write_text(identity)
    block = 1024**2
    with destination.open('ab') as stream:
        while offset < row.size:
            checkpoint(f'Загрузка: {row.folder}; UID: {row.uid}; смещение: {offset}')
            length = min(block, row.size-offset)
            field = f'BODY.PEEK[]<{offset}.{length}>'
            try:
                response = imap_call(client, 'UID FETCH ' + field, row.folder, [row.uid],
                    lambda: client.fetch([row.uid], [field]))
            except ReadError:
                if block <= 1024**2: raise
                block //= 2
                continue
            data = response.get(row.uid, {}).get(f'BODY[]<{offset}>'.encode())
            if not isinstance(data, bytes) or len(data) != length:
                raise SourceChanged(f'IMAP UID FETCH; папка: {row.folder}; UID: {row.uid}; смещение: {offset}; неполное письмо.')
            stream.write(data)
            digest.update(data)
            offset += len(data)
            block = min(8*1024**2, block*2)
            if hasattr(checkpoint, 'advance'):
                checkpoint.advance(offset, len(data))
        stream.flush()
        import os
        os.fsync(stream.fileno())
    marker.unlink(missing_ok=True)
    return digest.hexdigest()
