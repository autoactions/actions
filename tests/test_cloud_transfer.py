"""Selected existing-file transfer: synthetic native API, no external effects."""
import json
import unittest
from unittest.mock import patch
from test_cloud_download import cloud, Native, Receipt, ATTEMPT, DEST
import cloud_transfer as transfer

class Storage(Native):
    def __init__(self, extra=None, **kw):
        super().__init__(target={
            '/source/selected':None, '/source/selected/folder':None,
            '/source/selected/folder/one':b'one',
            '/source/selected/empty':None, '/source/other':b'other',
            **(extra or {})},**kw)
    def storages(self):
        return [
            {'mount_path':'/source','driver':'PikPak','status':'work'},
            {'mount_path':'/destination','driver':'WebDav','status':'work',
             'addition':json.dumps({'address':'https://app.koofr.net/dav/Koofr'})},
        ]

class TransferTests(unittest.TestCase):
    def run_transfer(self,api,receipt,operation='copy',source='/source/selected',destination=DEST):
        with patch.object(transfer,'verify_target_after_source_removal'):
            transfer.run_transfer(api,(ATTEMPT,source,destination,operation),receipt)
    def test_directory_copy_preserves_name_structure_empty_and_source(self):
        api,r=Storage(),Receipt()
        self.run_transfer(api,r)
        self.assertEqual(r.value['status'],'succeeded')
        self.assertEqual(api.tree[DEST+'/selected/folder/one'],b'one')
        self.assertIn(DEST+'/selected/empty',api.tree)
        self.assertIn('/source/selected/folder/one',api.tree)
        self.assertNotIn('/source/selected', [x[1] for x in api.calls if x[0]=='/api/fs/remove'])
    def test_directory_move_cleans_only_verified_selected_tree(self):
        api,r=Storage(),Receipt()
        self.run_transfer(api,r,'move')
        self.assertEqual(api.tree[DEST+'/selected/folder/one'],b'one')
        self.assertIn(DEST+'/selected/empty',api.tree)
        self.assertEqual(api.tree['/source/other'],b'other')
        self.assertFalse(any(p.startswith('/source/selected') for p in api.tree))
        self.assertEqual(r.value['removed_files'],1)
        self.assertEqual(r.value['removed_dirs'],3)
    def test_same_content_reuses_and_conflict_never_overwrites(self):
        base={DEST+'/selected':None,DEST+'/selected/folder':None,DEST+'/selected/empty':None}
        api=Storage(extra={**base,DEST+'/selected/folder/one':b'one'})
        self.run_transfer(api,Receipt())
        self.assertFalse(any(x[0]=='/api/fs/copy' for x in api.calls))
        api=Storage(extra={**base,DEST+'/selected/folder/one':b'bad'})
        with self.assertRaises(transfer.TransferError):
            self.run_transfer(api,Receipt(),'move')
        self.assertEqual(api.tree[DEST+'/selected/folder/one'],b'bad')
        self.assertFalse(any(x[0] in ('/api/fs/copy','/api/fs/remove') for x in api.calls))
    def test_file_copy_preserves_name_and_source(self):
        api=Storage()
        self.run_transfer(api,Receipt(),source='/source/other')
        self.assertEqual(api.tree[DEST+'/other'],b'other')
        self.assertEqual(api.tree['/source/other'],b'other')
    def test_overlaps_and_unknown_alias_reject_before_writes(self):
        api=Storage()
        with self.assertRaises(transfer.TransferError):
            self.run_transfer(api,Receipt(),'move',destination='/source/selected/folder')
        self.assertFalse(api.calls)
        api=Storage()
        api.storages=lambda:[
            {'mount_path':'/source','driver':'PikPak'},
            {'mount_path':'/destination','driver':'PikPak'}]
        with self.assertRaises(transfer.TransferError):
            self.run_transfer(api,Receipt(),'move')
        self.assertFalse(any(x[0] in ('/api/fs/copy','/api/fs/remove') for x in api.calls))
    def test_source_change_after_copy_prevents_all_removal(self):
        api=Storage()
        old=api.call
        def change(route,method='GET',payload=None,query=None):
            result=old(route,method,payload,query)
            if route=='/api/fs/copy':
                api.tree['/source/selected/folder/one']=b'new'
            return result
        api.call=change
        with self.assertRaises(transfer.TransferError):
            self.run_transfer(api,Receipt(),'move')
        self.assertFalse(any(x[0]=='/api/fs/remove' for x in api.calls))
        self.assertEqual(api.tree['/source/selected/folder/one'],b'new')
    def test_unknown_copy_no_source_removal(self):
        api=Storage(copy_error=True)
        with self.assertRaises(transfer.TransferError) as error:
            self.run_transfer(api,Receipt(),'move')
        self.assertEqual(error.exception.status,'unknown')
        self.assertFalse(any(x[0]=='/api/fs/remove' for x in api.calls))
        self.assertEqual(sum(x[0]=='/api/fs/copy' for x in api.calls),1)

    def test_new_directory_child_is_never_removed(self):
        api=Storage()
        old=api.call
        def change(route,method='GET',payload=None,query=None):
            result=old(route,method,payload,query)
            if route=='/api/fs/copy':
                api.tree['/source/selected/new']=b'new'
            return result
        api.call=change
        with self.assertRaises(transfer.TransferError):
            self.run_transfer(api,Receipt(),'move')
        self.assertFalse(any(x[0]=='/api/fs/remove' for x in api.calls))
        self.assertEqual(api.tree['/source/selected/new'],b'new')

    def test_partial_move_stops_at_unknown_deletion(self):
        api=Storage()
        old=api.call
        def uncertain(route,method='GET',payload=None,query=None):
            if route=='/api/fs/remove' and payload['names']==['empty']:
                api.calls.append((route,payload,query))
                raise transfer.TransferError('openlist_api','request_unavailable','unknown')
            return old(route,method,payload,query)
        api.call=uncertain
        r=Receipt()
        with self.assertRaises(transfer.TransferError):
            self.run_transfer(api,r,'move')
        self.assertEqual(r.value['removed_files'],1)
        self.assertIn('/source/selected/empty',api.tree)
        self.assertEqual(sum(x[0]=='/api/fs/remove' for x in api.calls),2)
        self.assertEqual(api.tree[DEST+'/selected/folder/one'],b'one')

    def test_move_detects_same_size_same_timestamp_content_change_on_either_side(self):
        import hashlib
        import openlist_api
        for changed in ('/source/other', DEST + '/other'):
            with self.subTest(changed=changed):
                api, receipt = Storage(), Receipt()
                def metadata(path):
                    content = api.tree[path]
                    return {'size': len(content), 'is_dir': False,
                            'modified': '2026-12-11T00:00:00Z',
                            'created': '2026-12-10T00:00:00Z',
                            'raw_url': 'https://fixture.test' + path}
                api.get_file = metadata
                def digest(url, size, deadline, algorithm='sha256'):
                    path = url.removeprefix('https://fixture.test')
                    return hashlib.new(algorithm, api.tree[path]).hexdigest()
                delivery = transfer.deliver_tree
                def mutate_after_delivery(*args, **kwargs):
                    files = delivery(*args, **kwargs)
                    api.tree[changed] = b'ALTER'
                    return files
                with patch.object(transfer, 'deliver_tree', side_effect=mutate_after_delivery), \
                     patch.object(openlist_api, 'stream_sha256', side_effect=digest), \
                     patch.object(openlist_api, 'stream_hash', side_effect=digest), \
                     patch.object(transfer, 'stream_hash', side_effect=digest), \
                     patch.object(openlist_api, 'probe_readable'):
                    with self.assertRaises(transfer.TransferError):
                        transfer.run_transfer(api, (ATTEMPT, '/source/other', DEST, 'move'), receipt)
                self.assertIn('/source/other', api.tree)
                self.assertFalse(any(x[0] == '/api/fs/remove' for x in api.calls))
                self.assertEqual(api.tree[changed], b'ALTER')

    def test_directory_move_validates_every_file_before_first_removal(self):
        import hashlib
        import openlist_api
        for changed in ('/source/selected/folder/z', DEST + '/selected/folder/z'):
            with self.subTest(changed=changed):
                api, receipt = Storage(extra={'/source/selected/folder/z': b'old'}), Receipt()
                def metadata(path):
                    return {'size': len(api.tree[path]), 'is_dir': False,
                            'modified': '2026-12-11T00:00:00Z',
                            'created': '2026-12-10T00:00:00Z',
                            'raw_url': 'https://fixture.test' + path}
                api.get_file = metadata
                def digest(url, size, deadline, algorithm='sha256'):
                    return hashlib.new(algorithm, api.tree[url.removeprefix('https://fixture.test')]).hexdigest()
                delivery = transfer.deliver_tree
                def mutate(*args, **kwargs):
                    files = delivery(*args, **kwargs)
                    api.tree[changed] = b'new'
                    return files
                with patch.object(transfer, 'deliver_tree', side_effect=mutate), \
                     patch.object(openlist_api, 'stream_sha256', side_effect=digest), \
                     patch.object(openlist_api, 'stream_hash', side_effect=digest), \
                     patch.object(transfer, 'stream_hash', side_effect=digest), \
                     patch.object(openlist_api, 'probe_readable'):
                    with self.assertRaises(transfer.TransferError):
                        transfer.run_transfer(api, (ATTEMPT, '/source/selected', DEST, 'move'), receipt)
                self.assertEqual(api.tree.get('/source/selected/folder/one'), b'one')
                self.assertFalse(any(x[0] == '/api/fs/remove' for x in api.calls))
                self.assertEqual(receipt.value['removed_files'], 0)
