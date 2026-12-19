import os
import unittest
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import requests

from samsung_firmware.config import Settings
from samsung_firmware.events import firmware_events
from samsung_firmware.files import load_json
from samsung_firmware.notify import enqueue, notify, queue_path
from test_versions_events import NEW_BETA, NEW_TEST, STABLE, events, fus_record, record


class OfficialNotifyTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        environment = patch.dict(os.environ, {'TG_BOT_TOKEN': 'offline-test', 'TG_USER_ID': '12345',
                                             'FW_NOTIFY_GROUPS': 'true', 'FW_NOTIFICATIONS': 'true',
                                             'FW_NOTIFY_BATCH_SECONDS': '0'}, clear=True)
        environment.start()
        self.addCleanup(environment.stop)
        self.settings = Settings.from_env(Path(temporary.name))
        clock = patch('samsung_firmware.notify.time.time', return_value=10000)
        self.clock = clock.start()
        self.addCleanup(clock.stop)
        sleep = patch('samsung_firmware.notify.time.sleep')
        sleep.start()
        self.addCleanup(sleep.stop)
        session = patch('samsung_firmware.notify.requests.Session')
        self.session = session.start().return_value.__enter__.return_value
        self.addCleanup(session.stop)
        self.response = self.session.post.return_value.__enter__.return_value
        self.response.status_code = 200
        self.response.json.return_value = {'ok': True}

    def state(self, item):
        return {'SM-F9260': {'CHC': item}}

    def test_existing_and_initial_official_versions_are_never_backfilled(self):
        item = fus_record(stable=NEW_TEST, fus=NEW_TEST)
        for initial in ('true', 'false'):
            with self.subTest(initial=initial), patch.dict(os.environ, {'FW_NOTIFY_INITIAL': initial}):
                self.assertEqual(firmware_events({}, self.state(deepcopy(item)), [('SM-F9260', 'CHC')]), [])
                self.assertEqual(firmware_events(self.state(item), self.state(deepcopy(item)), [('SM-F9260', 'CHC')]), [])
        # The first update after the saved release is eligible, even if FUS fails.
        newer = fus_record(stable=NEW_TEST.replace('ZI1', 'ZI2'), status='error')
        update = events(item, newer)[0]
        self.assertEqual(update['fota']['earlier'], NEW_TEST)
        self.assertEqual(update['fota']['current'], newer['最新正式版'])

    def test_failed_fota_and_component_fill_ins_are_silent(self):
        item = record(stable=NEW_TEST)
        item['抓取状态']['stable'] = 'connection_error'
        self.assertEqual(events(record(), item), [])
        for baseline in ('暂无正式版', ''):
            self.assertEqual(events(record(stable=baseline), record(stable=NEW_TEST)), [])
        before = 'X920ZCSADZH1/X920CHNADZH1/'
        after = before + 'X920ZCSADZH1/X920ZCSADZH1'
        self.assertEqual(events(record(stable=before), record(stable=after)), [])

    def test_official_updates_reach_both_recipients_without_fus(self):
        for index, status in enumerate(('disabled', 'unavailable', 'error', 'stale', 'available'), 1):
            with self.subTest(status=status):
                newer = NEW_TEST.replace('ZI1', 'ZI' + str(index))
                item = fus_record(stable=newer, fus=newer, status=status)
                update = events(record(), item)[0]
                enqueue(self.settings, [update], '-10012345')
                self.clock.return_value += 2000
                notify(self.settings, '-10012345', self.state(item))
                sent = [call.kwargs['json'] for call in self.session.post.call_args_list[-2:]]
                self.assertEqual({message['chat_id'] for message in sent}, {'12345', '-10012345'})
                self.assertEqual(sent[0]['text'], sent[1]['text'])
                self.assertTrue(sent[0]['text'].startswith('三星正式版更新—共<1>台机型(1/1)'))
                self.assertIn('原正式版：' + STABLE.split('/')[0], sent[0]['text'])
                self.assertIn('最新正式版：' + newer.split('/')[0], sent[0]['text'])
                self.assertNotIn('FUS 新版本上线', sent[0]['text'])
                links = [entity['url'] for entity in sent[0]['entities']]
                self.assertIn('https://doc.samsungmobile.com/SM-F9260/CHC/doc.html', links)
                self.assertEqual('下载地址' in sent[0]['text'], status == 'available')
                calls = self.session.post.call_count
                enqueue(self.settings, events(item, deepcopy(item)), '-10012345')
                notify(self.settings, '-10012345', self.state(item))
                self.assertEqual(self.session.post.call_count, calls)

    def test_group_only_official_updates_respect_group_pause(self):
        item = record(stable=NEW_TEST)
        with patch.dict(os.environ, {'TG_USER_ID': ''}):
            enqueue(self.settings, events(record(), item), '-10012345')
            with patch.dict(os.environ, {'FW_NOTIFY_GROUPS': 'false'}):
                notify(self.settings, '-10012345', self.state(item))
                self.session.post.assert_not_called()
            notify(self.settings, '-10012345', self.state(item))
            self.session.post.assert_called_once()
            self.assertEqual(self.session.post.call_args.kwargs['json']['chat_id'], '-10012345')

    def test_official_batch_retains_baseline_and_merges_successive_updates(self):
        first = record(stable=NEW_TEST)
        latest = record(stable=NEW_TEST.replace('ZI1', 'ZI2'))
        with patch.dict(os.environ, {'FW_NOTIFY_BATCH_SECONDS': '300'}):
            enqueue(self.settings, events(record(), first))
            notify(self.settings, data=self.state(first))
            self.session.post.assert_not_called()
            queue = load_json(queue_path(self.settings))
            self.assertFalse(next(iter(queue.values())).get('suppressed_at'))
            self.clock.return_value = 10100
            enqueue(self.settings, events(first, latest))
            pending = next(iter(load_json(queue_path(self.settings)).values()))
            self.assertEqual(pending['fota']['earlier'], STABLE)
            self.assertEqual(pending['fota']['current'], latest['最新正式版'])
            self.clock.return_value = 10301
            notify(self.settings, data=self.state(latest))
        self.session.post.assert_called_once()
        text = self.session.post.call_args.kwargs['json']['text']
        self.assertIn('原正式版：' + STABLE.split('/')[0], text)
        self.assertIn('最新正式版：' + latest['最新正式版'].split('/')[0], text)

    def test_official_test_and_fus_updates_share_sections_and_correct_links(self):
        fus = NEW_TEST.replace('ZI1', 'ZI2')
        item = fus_record([NEW_BETA], stable=NEW_TEST, fus=fus)
        update = events(record(), item)[0]
        self.assertEqual(update['fota']['current'], NEW_TEST)
        self.assertEqual(update['stable']['current'], fus)
        self.assertNotIn('url', update['fota'])
        enqueue(self.settings, [update])
        notify(self.settings, data=self.state(item))
        self.session.post.assert_called_once()
        message = self.session.post.call_args.kwargs['json']
        self.assertIn('三星新增内测固件—共<1>台机型(1/1)', message['text'])
        self.assertIn('三星正式版更新—共<1>台机型(1/1)', message['text'])
        self.assertIn('三星 FUS 新版本上线—共<1>台机型(1/1)', message['text'])
        encoded = message['text'].encode('utf-16-le')
        labels = [encoded[entity['offset'] * 2:(entity['offset'] + entity['length']) * 2].decode('utf-16-le')
                  for entity in message['entities']]
        self.assertEqual(labels, ['更新说明', '下载地址', '更新说明'])
        self.assertEqual(message['text'].count('原正式版：'), 1)
        self.assertEqual(message['text'].count('FUS 版本：'), 1)

    def test_pending_official_update_waits_for_current_fota_evidence(self):
        item = record(stable=NEW_TEST)
        update = events(record(), item)[0]
        enqueue(self.settings, [update])
        notify(self.settings)
        item['抓取状态']['stable'] = 'http_503'
        notify(self.settings, data=self.state(item))
        self.session.post.assert_not_called()
        item['抓取状态']['stable'] = 'ok'
        notify(self.settings, data=self.state(item))
        self.session.post.assert_called_once()

    def test_official_retry_preserves_successful_recipient_progress(self):
        item = record(stable=NEW_TEST)
        update = events(record(), item)[0]
        enqueue(self.settings, [update], '-10012345')
        self.response.json.side_effect = [{'ok': True}, {'ok': False}]
        notify(self.settings, '-10012345', self.state(item))
        original, failed = [call.kwargs['json'] for call in self.session.post.call_args_list]
        self.assertEqual(original['chat_id'], '-10012345')
        self.assertEqual(failed['chat_id'], '12345')
        self.response.json.side_effect = None
        self.clock.return_value = 10061
        notify(self.settings, '-10012345')
        self.assertEqual(self.session.post.call_count, 2)
        notify(self.settings, '-10012345', self.state(item))
        self.assertEqual(self.session.post.call_count, 3)
        self.assertEqual(self.session.post.call_args.kwargs['json'], failed)
        notify(self.settings, '-10012345', self.state(item))
        self.assertEqual(self.session.post.call_count, 3)

    def test_obsolete_official_fragment_does_not_repeat_successful_pages(self):
        item = record([NEW_BETA], stable=NEW_TEST)
        update = events(record(), item)[0]
        update['name'] = 'A' * 3700
        enqueue(self.settings, [update])
        self.response.json.side_effect = [{'ok': True}, {'ok': False}]
        notify(self.settings, data=self.state(item))
        first_page = self.session.post.call_args_list[0].kwargs['json']
        self.assertIn('三星新增内测固件', first_page['text'])
        self.assertEqual(self.session.post.call_count, 2)
        item['最新正式版'] = NEW_TEST.replace('ZI1', 'ZI2')
        self.response.json.side_effect = None
        self.clock.return_value = 10061
        notify(self.settings, data=self.state(item))
        self.assertEqual(self.session.post.call_count, 2)
        self.assertTrue(next(iter(load_json(queue_path(self.settings)).values()))['delivered_at'])

    def test_network_failure_keeps_official_update_for_retry(self):
        item = record(stable=NEW_TEST)
        update = events(record(), item)[0]
        enqueue(self.settings, [update])
        self.session.post.side_effect = requests.ConnectTimeout()
        notify(self.settings, data=self.state(item))
        self.assertFalse(next(iter(load_json(queue_path(self.settings)).values())).get('delivered_at'))
        self.session.post.side_effect = None
        notify(self.settings, data=self.state(item))
        self.assertTrue(next(iter(load_json(queue_path(self.settings)).values()))['delivered_at'])
