import asyncio
import importlib.util
import io
import json
import sys
import tempfile
import threading
import types
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np
from PIL import Image

ROOT = Path(__file__).resolve().parents[2]
PACKAGE = 'memory_sender_test'
pkg = types.ModuleType(PACKAGE)
pkg.__path__ = [str(ROOT)]
sys.modules[PACKAGE] = pkg
folder = types.ModuleType('folder_paths')
folder.get_output_directory = lambda: '/unused'
folder.base_path = '/unused'
server = types.ModuleType('server')
server.PromptServer = types.SimpleNamespace(instance=types.SimpleNamespace(routes=types.SimpleNamespace(get=lambda *args: lambda f: f)))
scheduler = types.ModuleType(PACKAGE + '.telegram_modules.utils.schedulerl_sel')
scheduler.SchedulerSelectorKSampler = object
with patch.dict(sys.modules, {'folder_paths': folder, 'server': server, scheduler.__name__: scheduler}):
    spec = importlib.util.spec_from_file_location(PACKAGE + '.telegram_sender', ROOT / 'telegram_sender.py')
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)


class Tensor:
    def __init__(self, data): self.data = data
    def cpu(self): return self
    def numpy(self): return self.data


class ImmediateThread:
    def __init__(self, target, args, daemon): self.target, self.args = target, args
    def start(self): self.target(*self.args)


class SenderMemoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.out = Path(self.tmp.name)
        (self.out / 'existing.png').write_bytes(b'existing')
        self.node = mod.TelegramSender()
        self.node.output_dir = str(self.out)
        self.node._get_full_config = lambda: {'bot_token': 'fake-token', 'default_chat_id': '123'}
        self.posts = []
        self.response_ok = True
        def post(url, data, files, timeout):
            kind, (name, stream, mime) = next(iter(files.items()))
            payload = stream.read()
            self.posts.append((url, data, kind, name, mime, payload))
            return types.SimpleNamespace(ok=self.response_ok, text='fake failure', status_code=429)
        self.patches = [patch.object(mod.requests, 'post', side_effect=post), patch.object(mod.threading, 'Thread', ImmediateThread), patch.object(mod.time, 'sleep')]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)

    def run_node(self, images, **kwargs):
        result = asyncio.run(self.node.send_to_telegram(images, retry_count=2, retry_delay=0, subdirectory_name='ignored', **kwargs))
        self.assertIs(result[0], images)
        self.assertEqual(sorted(p.name for p in self.out.iterdir()), ['existing.png'])
        self.assertEqual((self.out / 'existing.png').read_bytes(), b'existing')

    @staticmethod
    def image(w=12, h=8, channels=3, value=0.5):
        return Tensor(np.full((h, w, channels), value, dtype=np.float32))

    def assert_attachment(self, post, fmt, mime):
        self.assertEqual(post[4], mime)
        image = Image.open(io.BytesIO(post[5]))
        self.assertEqual(image.format, fmt)
        image.load()
        return image

    def test_photo_document_metadata_and_resize(self):
        prompt = {'1': {'class_type': 'KSampler', 'inputs': {'seed': 123}}}
        self.run_node([self.image(20, 10)], send_as_document=True, landscape_max_width=10, filename_prefix='test_%seed%', enable_enhanced_metadata=False, prompt=prompt, extra_pnginfo={'workflow': {'a': 1}})
        self.assertEqual(len(self.posts), 2)
        photo, doc = self.posts
        self.assertEqual((photo[2], photo[3]), ('photo', 'test_123_resized.jpg'))
        self.assertEqual(self.assert_attachment(photo, 'JPEG', 'image/jpeg').size, (10, 5))
        self.assertEqual((doc[2], doc[3]), ('document', 'test_123.png'))
        img = self.assert_attachment(doc, 'PNG', 'image/png')
        self.assertEqual(json.loads(img.info['prompt']), prompt)
        self.assertEqual(json.loads(img.info['workflow']), {'a': 1})

    def test_multiple_images_no_resize(self):
        self.run_node([self.image(value=.1), self.image(value=.9)], filename_prefix='batch')
        self.assertEqual(len(self.posts), 2)
        imgs = [self.assert_attachment(p, 'PNG', 'image/png') for p in self.posts]
        self.assertNotEqual(imgs[0].getpixel((0, 0)), imgs[1].getpixel((0, 0)))

    def test_retry_failure_sends_full_bytes_and_no_files(self):
        self.response_ok = False
        self.run_node([self.image()], filename_prefix='fail')
        self.assertEqual(len(self.posts), 2)
        self.assertEqual(self.posts[0][5], self.posts[1][5])
        for post in self.posts: self.assert_attachment(post, 'PNG', 'image/png')

    def test_no_token_or_chat_no_files(self):
        for config in ({'default_chat_id': '123'}, {'bot_token': 'fake'}):
            self.node._get_full_config = lambda: config
            self.run_node([self.image()], filename_prefix='fail')
        self.assertEqual(self.posts, [])

    def test_compression_and_fallback(self):
        data = io.BytesIO()
        Image.new('RGB', (20, 10), 'red').save(data, 'PNG')
        original = ('x.png', data.getvalue(), 'image/png')
        compressed = self.node._compress_image(original, target_size=1)
        self.assertTrue(compressed[0].endswith('_compressed.jpg'))
        self.assert_attachment(('', '', '', compressed[0], compressed[2], compressed[1]), 'JPEG', 'image/jpeg')
        rgba = io.BytesIO()
        Image.new('RGBA', (20, 10)).save(rgba, 'PNG')
        original = ('a.png', rgba.getvalue(), 'image/png')
        self.assertEqual(self.node._resize_image(original, 5, 5), original)
        self.assertEqual(self.node._compress_image(original), original)
        self.run_node([self.image(20, 10, 4)], landscape_max_width=5)
        self.assert_attachment(self.posts[0], 'PNG', 'image/png')

    def test_large_photo_enters_compression_branch(self):
        data = io.BytesIO()
        Image.new('RGB', (20, 10), 'red').save(data, 'PNG')
        large = ('large.png', data.getvalue() + b'\0' * (10 * 1024 * 1024), 'image/png')
        with patch.object(self.node, '_resize_image', return_value=large):
            self.run_node([self.image()], filename_prefix='large', send_as_document=True)
        self.assertEqual(len(self.posts), 2)
        self.assert_attachment(self.posts[0], 'JPEG', 'image/jpeg')
        self.assert_attachment(self.posts[1], 'PNG', 'image/png')

    def test_uncertain_request_exception_is_not_retried(self):
        with patch.object(mod.requests, 'post', side_effect=RuntimeError('network')) as post:
            self.run_node([self.image()], filename_prefix='exception')
        self.assertEqual(post.call_count, 1)

    def test_spoiler_flag_sent_on_photo_and_skips_unprotected_document(self):
        self.run_node([self.image()], cover_with_spoiler=True, send_as_document=True, filename_prefix='spoiler')
        self.assertEqual(len(self.posts), 1)
        photo = self.posts[0]
        self.assertEqual(photo[2], 'photo')
        self.assertEqual(photo[1].get('has_spoiler'), 'true')
        self.assert_attachment(photo, 'PNG', 'image/png')

    def test_spoiler_is_off_by_default(self):
        self.run_node([self.image()], filename_prefix='plain')
        self.assertEqual(len(self.posts), 1)
        self.assertNotIn('has_spoiler', self.posts[0][1])


class RealThreadTests(unittest.TestCase):
    def setUp(self):
        self.node = mod.TelegramSender()
        self.node._get_full_config = lambda: {'bot_token': 'fake-token', 'default_chat_id': '123'}
        self.release = threading.Event()
        self.lock = threading.Lock()
        self.started = threading.Event()
        self.finished = threading.Event()
        self.calls = []
        self.active = 0
        self.max_active = 0
        self.addCleanup(self.release.set)

    def submit(self, count, **kwargs):
        return asyncio.run(self.node.send_to_telegram(
            [SenderMemoryTests.image(value=i / 10) for i in range(count)],
            retry_count=2, retry_delay=0, **kwargs))

    def test_saturation_bounds_workers_and_releases_photo_document(self):
        def post(url, data, files, timeout):
            kind, (_, stream, _) = next(iter(files.items()))
            payload = stream.read()
            with self.lock:
                self.active += 1
                self.max_active = max(self.active, self.max_active)
                self.calls.append((kind, payload))
                if len(self.calls) >= 2: self.started.set()
            if not self.release.wait(5): raise RuntimeError('test timeout')
            with self.lock:
                self.active -= 1
                if len(self.calls) == 8 and self.active == 0: self.finished.set()
            return types.SimpleNamespace(ok=True)

        with patch.object(mod.requests, 'post', side_effect=post), patch.object(mod.time, 'sleep'):
            with self.assertRaisesRegex(mod.UploadCapacityError, 'image 4'):
                self.submit(5, send_as_document=True)
            self.assertTrue(self.started.wait(3))
            self.assertEqual(self.max_active, 2)
            self.assertFalse(mod._image_slots.acquire(blocking=False))
            self.release.set()
            self.assertTrue(self.finished.wait(5))
        self.assertEqual(len(self.calls), 8)
        self.assertEqual(sum(k == 'photo' for k, _ in self.calls), 4)
        self.assertEqual(sum(k == 'document' for k, _ in self.calls), 4)
        for _, payload in self.calls:
            Image.open(io.BytesIO(payload)).load()
        # Workers may be returning from post while the last event is set.
        for _ in range(4): self.assertTrue(mod._image_slots.acquire(timeout=3))
        for _ in range(4): mod._image_slots.release()

    def test_start_and_processing_failure_release_slot(self):
        with patch.object(mod.threading.Thread, 'start', side_effect=RuntimeError('start failed')):
            with self.assertRaisesRegex(RuntimeError, 'start failed'): self.submit(1)
        with patch.object(self.node, '_resize_image', side_effect=RuntimeError('encode failed')):
            with self.assertRaisesRegex(RuntimeError, 'encode failed'): self.submit(1)
        for _ in range(4): self.assertTrue(mod._image_slots.acquire(blocking=False))
        for _ in range(4): mod._image_slots.release()

    def test_worker_exception_releases_slot(self):
        done = threading.Event()
        def fail(*args):
            done.set()
            raise RuntimeError('worker failure')
        with patch.object(self.node, '_send_telegram_request', side_effect=fail):
            self.submit(1)
            self.assertTrue(done.wait(3))
            for _ in range(4): self.assertTrue(mod._image_slots.acquire(timeout=3))
            for _ in range(4): mod._image_slots.release()


if __name__ == '__main__': unittest.main()
