"""Join compatible stopped connections into one lossless deliverable."""
from __future__ import annotations

import copy
from pathlib import Path
import re
import shutil
import subprocess
import uuid

from .accounting import qualified_segments, source_coverage
from .record import probe_media
from .timeline import packet_clocks
from .util import file_signature, now_iso, sanitize_text, sha256_file


def finalize(paths, status: dict, save, validate, manifest=None) -> dict:
    if status.get('recording_mode') != 'single':
        return status
    coverage = source_coverage(status, manifest or {}, paths.segments_dir)
    status['coverage'] = coverage
    if coverage['passed'] < coverage['total'] or not coverage['total']:
        status['single_file'] = {
            'state': 'partial' if coverage['passed'] else 'failed', 'part_count': coverage['passed'],
            'error': f"源片段通过 {coverage['passed']}/{coverage['total']}，已保留现有文件。",
        }
        return status
    selected = qualified_segments(status.get('mp4_files') or [])
    # A repair may be appended much later than its neighbours. TS names encode
    # capture order; the order in which remux results arrive does not.
    def capture_order(name):
        return [int(part) if part.isdigit() else part for part in re.split(r'(\d+)', name)]
    good = [selected[name] for name in sorted(selected, key=capture_order)]
    previous = status.get('single_file') or {}
    outputs = {item['output'] for item in good}
    covered_by_master = {Path(name).name for name in good[0].get('aggregate_sources', [])}
    if len(outputs) == 1 and (len(good) == 1 or covered_by_master == set(selected)):
        item = good[0]
        target = Path(item['output'])
        try:
            fingerprint = file_signature(target)
            if (previous.get('state') == 'complete' and previous.get('part_count') == len(good)
                    and previous.get('output') == str(target) and previous.get('full_decode')
                    and previous.get('output_signature') == fingerprint):
                return status
            if item.get('sha256') and sha256_file(target) != item['sha256']:
                raise ValueError('MP4 与封装时的校验值不符')
            proof = validate(target, float(item.get('duration') or 0))
            if file_signature(target) != fingerprint:
                raise ValueError('校验期间 MP4 发生变化')
            status['single_file'] = {**previous, 'state': 'complete', 'part_count': len(good),
                                     'output': str(target), 'sha256': item.get('sha256'),
                                     'output_signature': fingerprint, 'full_decode': proof}
            status['single_file'].pop('error', None)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
            status['single_file'] = {'state': 'failed', 'error': sanitize_text(str(exc)), 'part_count': len(good)}
        return status
    output_dir = Path(status['output_dir'])
    target = paths.mp4_dir / f'recording-{uuid.uuid4().hex[:10]}.mp4'
    listing = paths.job_dir / f'single-{uuid.uuid4().hex[:10]}.ffconcat'
    try:
        sources = [Path(item['source']) for item in good]
        if any(not p.is_file() or p.is_symlink() or p.parent.resolve() != paths.segments_dir.resolve() for p in sources):
            raise ValueError('缺少对应原始录制文件，保留现有 MP4。')
        snapshots = [file_signature(p) for p in sources]
        signatures = []
        infos = []
        for source in sources:
            info = probe_media(source)
            streams = info.get('streams') or []
            video = next(s for s in streams if s.get('codec_type') == 'video')
            audio = next(s for s in streams if s.get('codec_type') == 'audio')
            signatures.append(tuple(video.get(k) for k in ('codec_name', 'width', 'height', 'pix_fmt', 'profile'))
                              + tuple(audio.get(k) for k in ('codec_name', 'sample_rate', 'channels')))
            infos.append(info)
        if len(set(signatures)) != 1:
            status['single_file'] = {'state': 'incompatible', 'part_count': len(good),
                                     'error': '连接间编码、分辨率或音轨改变，无法无损合为单文件；原文件全部保留。'}
            return status
        if shutil.disk_usage(output_dir).free < sum(Path(x['output']).stat().st_size for x in good) + 256 * 1024**2:
            raise ValueError('剩余空间不足以安全生成总文件，连接素材保留。')
        lines = ['ffconcat version 1.0']
        for source in sources:
            lines.append("file '" + str(source).replace("'", "'\\''") + "'")
        listing.write_text('\n'.join(lines) + '\n', encoding='utf-8')
        command = ['ffmpeg', '-hide_banner', '-nostdin', '-v', 'error', '-n',
                   '-f', 'concat', '-safe', '0', '-i', str(listing),
                   '-map', '0:v:0', '-map', '0:a:0', '-c', 'copy', '-avoid_negative_ts', 'make_zero']
        if signatures[0][0] == 'hevc':
            command += ['-tag:v', 'hvc1']
        command += ['-movflags', '+faststart', str(target)]
        duration = sum(float(x.get('format', {}).get('duration') or 0) for x in infos)
        proc = subprocess.run(command, capture_output=True, text=True,
                              timeout=max(60, min(1800, duration + 60)))
        if proc.returncode or proc.stderr.strip():
            raise ValueError(sanitize_text(proc.stderr)[-500:] or f'合并退出码 {proc.returncode}')
        info = probe_media(target)
        merged_duration = float(info.get('format', {}).get('duration') or 0)
        if merged_duration <= 0 or abs(merged_duration - duration) > max(.5, len(good) * .1):
            raise ValueError('合并前后时长不匹配，保留连接素材。')
        packet_clocks(target, merged_duration)
        proof = validate(target, merged_duration)
        if any(file_signature(p) != signature for p, signature in zip(sources, snapshots)):
            raise ValueError('合并期间源文件发生变化，保留原文件。')
        size, digest = target.stat().st_size, sha256_file(target)
        originals = copy.deepcopy(good)
        by_output = {item['output'] for item in good}
        for item in status['mp4_files']:
            if item.get('ok') and item.get('output') in by_output:
                item.update(output=str(target), duration=merged_duration, size_bytes=size,
                            sha256=digest, decode_ok=True, aggregate_sources=[str(p) for p in sources])
        status['single_file'] = {'state': 'complete', 'part_count': len(good), 'output': str(target),
                                 'sha256': digest, 'parts': originals, 'full_decode': proof,
                                 'output_signature': file_signature(target),
                                 'completed_at': now_iso(), 'cleanup_pending': True,
                                 'note': '按连接捕获顺序无损拼接；断线缺失或并行画质切换的重叠未补齐/去重。'}
        save(status)
        # Commit the verified master before removing only unchanged derived MP4s.
        # Original TS files always remain available for recovery.
        for item in originals:
            old = Path(item['output'])
            if (old.is_file() and not old.is_symlink() and old.parent.resolve() == paths.mp4_dir.resolve()
                    and old.stat().st_size == item.get('size_bytes') and sha256_file(old) == item.get('sha256')):
                old.unlink()
        status['single_file']['cleanup_pending'] = False
    except (OSError, ValueError, RuntimeError, StopIteration, subprocess.SubprocessError) as exc:
        # A validation failure never removes any input or existing product.
        if status.get('single_file', {}).get('output') != str(target):
            target.unlink(missing_ok=True)
        status['single_file'] = {'state': 'failed', 'error': sanitize_text(str(exc)), 'part_count': len(good)}
    finally:
        listing.unlink(missing_ok=True)
    return status
