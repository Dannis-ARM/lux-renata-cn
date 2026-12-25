"""Offline unit tests for the Lux Renata translation pipeline."""
from __future__ import annotations
import json
import sqlite3
import tempfile
from pathlib import Path
from unittest import mock
from luxloc.core import apply_results, apply_translation_rules, ck3_validator, job_store, pack_mod, translation_rules
from luxloc.pipeline import batch_translate
from luxloc.quality import quality_audit, quality_fix, quality_status, retranslate_unresolved_shared_sources

class TestChunkingAndText:

    def test_pack_unique_sources_respects_char_budget(self) -> None:
        chunks = batch_translate.pack_unique_sources(['aaaa', 'bbbb', 'cccc', 'dddd'], max_chars=20)
        assert chunks == [['aaaa', 'bbbb'], ['cccc', 'dddd']]

    def test_translatable_text_detection(self) -> None:
        assert batch_translate.has_translatable_text('Hello world')
        assert batch_translate.has_translatable_text('$VALUE$ the ')
        assert not batch_translate.has_translatable_text('')
        assert not batch_translate.has_translatable_text('   ')
        assert not batch_translate.has_translatable_text('$DEFAULT_TITLE_NAME_ARTICLE$')
        assert not batch_translate.has_translatable_text('[Character.GetName]')

    def test_quote_ck3_normalizes_newlines_and_quotes(self) -> None:
        assert apply_results.quote_ck3('a\\nb') == 'a\\nb'
        assert apply_results.quote_ck3('a\nb') == 'a\\nb'
        assert apply_results.quote_ck3('say "hi"') == 'say \\"hi\\"'

class TestValidator:

    def test_valid_translation_preserves_tokens_in_any_order(self) -> None:
        source = 'Have [strong_hooks|E] on three [direct_vassals|E]'
        translation = '使[direct_vassals|E]中的三人被[strong_hooks|E]影响'
        valid, error = ck3_validator.validate_translation(source, translation)
        assert valid

    def test_missing_formatting_tag_fails(self) -> None:
        valid, _ = ck3_validator.validate_translation('Hello #EMP all#!', '你好 全部')
        assert not valid

    def test_empty_translation_for_real_text_fails(self) -> None:
        valid, _ = ck3_validator.validate_translation('Ministerial', '')
        assert not valid

    def test_empty_translation_for_article_is_allowed(self) -> None:
        valid, error = ck3_validator.validate_translation('the ', '')
        assert valid

    def test_newline_count_must_match(self) -> None:
        assert ck3_validator.validate_translation('a\\nb', '甲\\n乙')[0]
        assert not ck3_validator.validate_translation('a\\nb', '甲乙')[0]

    def test_concept_display_text_may_be_translated(self) -> None:
        source = "Can [Concept( 'legitimized', 'legitimize' )|E] child"
        translated = "可以[Concept( 'legitimized', '承认' )|E]孩子"
        assert ck3_validator.validate_translation(source, translated)[0]

    def test_grammar_helper_may_be_omitted(self) -> None:
        source = "[CharAreIs( 'are', 'is' )] not a military [governor|E]"
        translated = '并非一位军事[governor|E]'
        assert ck3_validator.validate_translation(source, translated)[0]

    def test_optional_tooltip_suffix(self) -> None:
        assert ck3_validator.validate_translation('under 5 [development]', '低于 5 [development|E]')[0]

class TestParsing:

    def test_parse_valid_id_map(self) -> None:
        parsed = apply_results.parse_json_payload('{"0": "你好", "1": "世界"}')
        assert parsed == {'0': '你好', '1': '世界'}

    def test_parse_repairs_missing_opening_quote(self) -> None:
        parsed = apply_results.parse_json_payload('{"0": "正常", "1": [Concept( \'a\' )|E] 文本", "2": "结尾"}')
        assert isinstance(parsed, dict)
        assert parsed['0'] == '正常'
        assert parsed['2'] == '结尾'
        assert 'Concept' in parsed['1']

    def test_parse_trailing_comma_and_fences(self) -> None:
        text = '```json\n{"0": "你好", "1": "世界",}\n```'
        parsed = apply_results.parse_json_payload(text)
        assert parsed == {'0': '你好', '1': '世界'}

    def test_load_results_id_map_handles_missing_id(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            chunk_map = root / 'map.json'
            results = root / 'res.jsonl'
            chunk_map.write_text(json.dumps({'chunk_0': {'0': 'Hello', '1': 'World'}}), encoding='utf-8')
            line = {'custom_id': 'chunk_0', 'response': {'candidates': [{'content': {'parts': [{'text': '{"0": "你好"}'}]}}], 'usageMetadata': {'promptTokenCount': 10, 'candidatesTokenCount': 5}}}
            results.write_text(json.dumps(line, ensure_ascii=False) + '\n', encoding='utf-8')
            source, key, stats = apply_results.load_results(results, chunk_map)
            assert source == {'Hello': '你好'}
            assert key == {}
            assert stats['ok_chunks'] == 1
            assert stats['prompt_tokens'] == 10

    def test_load_results_structured_record_array(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            chunk_map = root / 'map.json'
            results = root / 'res.jsonl'
            chunk_map.write_text(json.dumps({'chunk_0': {'0': 'Hello', '1': 'World'}}), encoding='utf-8')
            payload = json.dumps([{'id': '1', 'text': '世界'}], ensure_ascii=False)
            line = {'custom_id': 'chunk_0', 'response': {'candidates': [{'content': {'parts': [{'text': payload}]}}]}}
            results.write_text(json.dumps(line, ensure_ascii=False) + '\n', encoding='utf-8')
            source, key, stats = apply_results.load_results(results, chunk_map)
            assert source == {'World': '世界'}
            assert stats['ok_chunks'] == 1
            reasons = [e['reason'] for e in stats['error_details']]
            assert 'missing_ids' in reasons

    def test_load_results_legacy_key_map(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            results = root / 'res.jsonl'
            line = {'custom_id': 'chunk_0', 'response': {'candidates': [{'content': {'parts': [{'text': '{"KEY_A": "甲"}'}]}}]}}
            results.write_text(json.dumps(line, ensure_ascii=False) + '\n', encoding='utf-8')
            source, key, stats = apply_results.load_results(results, root / 'missing.json')
            assert source == {}
            assert key == {'KEY_A': '甲'}
            assert stats['ok_chunks'] == 1

class TestApplyResults:

    def _write_source(self, source_root: Path) -> None:
        loc = source_root / 'test_l_english.yml'
        loc.write_text('l_english:\n KEY_OK:0 "Hello $NAME$"\n KEY_BAD:0 "Hello #EMP world#!"\n KEY_MISS:0 "Missing"\n', encoding='utf-8-sig')

    def test_apply_updates_statuses_and_preserves_success(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source_root = root / 'src' / 'localization' / 'english'
            output_root = root / 'out' / 'localization' / 'simp_chinese'
            source_root.mkdir(parents=True)
            self._write_source(source_root)
            db_path = root / 'cache.db'
            chunk_map = root / 'map.json'
            chunk_map.write_text(json.dumps({'chunk_0': {'0': 'Hello $NAME$', '1': 'Hello #EMP world#!', '2': 'Missing'}}), encoding='utf-8')
            results = root / 'res.jsonl'
            line = {'custom_id': 'chunk_0', 'response': {'candidates': [{'content': {'parts': [{'text': json.dumps({'0': '你好 $NAME$', '1': '你好世界', '2': '缺失'}, ensure_ascii=False)}]}}], 'usageMetadata': {'promptTokenCount': 100, 'candidatesTokenCount': 50}}}
            results.write_text(json.dumps(line, ensure_ascii=False) + '\n', encoding='utf-8')
            with mock.patch.object(pack_mod, 'REFERENCE_MOD_ROOT', root / 'no_ref'):
                summary = apply_results.apply_results(results, source_root, db_path, output_root, chunk_map)
            assert summary['success_count'] == 2
            assert summary['fallback_count'] == 1
            assert summary['missing_count'] == 0
            conn = sqlite3.connect(db_path)
            rows = dict(conn.execute('SELECT key, status FROM translations').fetchall())
            conn.close()
            assert rows['KEY_OK'] == 'success'
            assert rows['KEY_BAD'] == 'fallback'
            out_yml = (output_root / 'test_l_simp_chinese.yml').read_text(encoding='utf-8-sig')
            assert '你好 $NAME$' in out_yml
            assert (root / 'out' / 'descriptor.mod').exists()
            line2 = {'custom_id': 'chunk_0', 'response': {'candidates': [{'content': {'parts': [{'text': '{"2": "新的"}'}]}}]}}
            results.write_text(json.dumps(line2, ensure_ascii=False) + '\n', encoding='utf-8')
            with mock.patch.object(pack_mod, 'REFERENCE_MOD_ROOT', root / 'no_ref'):
                summary2 = apply_results.apply_results(results, source_root, db_path, output_root, chunk_map)
            assert summary2['success_count'] >= 2
            conn = sqlite3.connect(db_path)
            ok_status = conn.execute("SELECT status FROM translations WHERE key='KEY_OK'").fetchone()[0]
            conn.close()
            assert ok_status == 'success'

    def test_article_rule_overrides_model_and_yaml_uses_canonical_syntax(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source_root = root / 'src'
            output_root = root / 'out'
            source_root.mkdir()
            (source_root / 'test_l_english.yml').write_text('l_english:\n key_article:0 "the "\n key2_article: "to "\n key_plain:0 "Hello"\n', encoding='utf-8-sig')
            db_path = root / 'cache.db'
            chunk_map = root / 'map.json'
            chunk_map.write_text(json.dumps({'chunk_0': {'0': 'the ', '1': 'to ', '2': 'Hello'}}), encoding='utf-8')
            results = root / 'res.jsonl'
            payload = json.dumps({'0': '这 ', '1': '向', '2': '你好'}, ensure_ascii=False)
            line = {'custom_id': 'chunk_0', 'response': {'candidates': [{'content': {'parts': [{'text': payload}]}}]}}
            results.write_text(json.dumps(line, ensure_ascii=False) + '\n', encoding='utf-8')
            with mock.patch.object(pack_mod, 'REFERENCE_MOD_ROOT', root / 'no_ref'):
                summary = apply_results.apply_results(results, source_root, db_path, output_root, chunk_map)
            assert summary['success_count'] == 3
            conn = sqlite3.connect(db_path)
            rows = dict(conn.execute('SELECT key, translated_text FROM translations').fetchall())
            conn.close()
            assert rows['key_article'] == '$articleblank_article$'
            assert rows['key2_article'] == '$articleblank_article$'
            assert rows['key_plain'] == '你好'
            out_yml = (output_root / 'test_l_simp_chinese.yml').read_text(encoding='utf-8-sig')
            assert ' key_article:0 "$articleblank_article$"' in out_yml
            assert ' key2_article: "$articleblank_article$"' in out_yml
            assert ' key_plain:0 "你好"' in out_yml
            assert ':0:' not in out_yml

    def test_reference_rule_overrides_model_output_for_structural_key(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source_root = root / 'src'
            output_root = root / 'out'
            source_root.mkdir()
            (source_root / 'test_l_english.yml').write_text('l_english:\n dynnp_ap:0 "ap "\n', encoding='utf-8-sig')
            db_path = root / 'cache.db'
            chunk_map = root / 'map.json'
            chunk_map.write_text(json.dumps({'chunk_0': {'0': 'ap '}}), encoding='utf-8')
            results = root / 'res.jsonl'
            payload = json.dumps({'0': 'ap '}, ensure_ascii=False)
            line = {'custom_id': 'chunk_0', 'response': {'candidates': [{'content': {'parts': [{'text': payload}]}}]}}
            results.write_text(json.dumps(line, ensure_ascii=False) + '\n', encoding='utf-8')
            reference = translation_rules.ReferenceIndex(en={'dynnp_ap': 'ap '}, cn={'dynnp_ap': '阿普· '})
            with mock.patch.object(pack_mod, 'REFERENCE_MOD_ROOT', root / 'no_ref'):
                summary = apply_results.apply_results(results, source_root, db_path, output_root, chunk_map, reference=reference)
            assert summary['success_count'] == 1
            conn = sqlite3.connect(db_path)
            text = conn.execute("SELECT translated_text FROM translations WHERE key='dynnp_ap'").fetchone()[0]
            conn.close()
            assert text == '阿普· '
            out_yml = (output_root / 'test_l_simp_chinese.yml').read_text(encoding='utf-8-sig')
            assert ' dynnp_ap:0 "阿普· "' in out_yml

class TestPackMod:

    def test_write_descriptor_preserves_remote_file_id(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            output_root = root / 'out' / 'localization' / 'simp_chinese'
            source_root = root / 'src' / 'localization' / 'english'
            output_root.mkdir(parents=True)
            source_root.mkdir(parents=True)
            mod_root = output_root.parents[1]
            descriptor = mod_root / 'descriptor.mod'
            descriptor.write_text('version="0.1.0"\nremote_file_id="3863110326"\n', encoding='utf-8')
            path = pack_mod.write_descriptor(output_root, source_root)
            content = path.read_text(encoding='utf-8')
            assert 'remote_file_id="3863110326"' in content
            assert f'name="{pack_mod.MOD_NAME}"' in content

    def test_write_descriptor_omits_remote_file_id_when_absent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            output_root = root / 'out' / 'localization' / 'simp_chinese'
            source_root = root / 'src' / 'localization' / 'english'
            output_root.mkdir(parents=True)
            source_root.mkdir(parents=True)
            path = pack_mod.write_descriptor(output_root, source_root)
            assert 'remote_file_id' not in path.read_text(encoding='utf-8')

class TestTranslationRules:

    def test_article_fragments_forced_to_blank_variable(self) -> None:
        for source in ('the ', 'the', 'to ', "l'", 'a ', 'an'):
            assert translation_rules.forced_translation('b_example_article', source) == translation_rules.ARTICLE_BLANK
        assert translation_rules.forced_translation('b_example', 'the ') is None
        assert translation_rules.forced_translation('b_example_article', 'Ministerial') is None
        assert translation_rules.forced_translation('b_example_article', '$DEFAULT_TITLE_NAME_ARTICLE$') is None

    def test_structural_keys_adopt_official_reference(self) -> None:
        reference = translation_rules.ReferenceIndex(en={'dynnp_ap': 'ap ', 'gothic_prefix': 'Gothic ', 'plain_key': 'Gothic'}, cn={'dynnp_ap': '阿普· ', 'gothic_prefix': '哥特', 'plain_key': '哥特语'})
        assert translation_rules.forced_translation('dynnp_ap', 'ap ', reference) == '阿普· '
        assert translation_rules.forced_translation('gothic_prefix', 'Gothic', reference) == '哥特'
        assert translation_rules.forced_translation('plain_key', 'Gothic', reference) is None
        assert translation_rules.forced_translation('dynnp_ap', 'other ', reference) is None
        assert translation_rules.forced_translation('dynnp_ap', 'ap ', None) is None

class TestApplyTranslationRules:

    def test_apply_rules_updates_db_and_output_idempotently(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / 'cache.db'
            conn = sqlite3.connect(db_path)
            conn.execute('\n                CREATE TABLE translations (\n                    file_path TEXT, key TEXT, version TEXT, source_text TEXT, source_hash TEXT,\n                    translated_text TEXT, status TEXT, retry_count INTEGER DEFAULT 0,\n                    PRIMARY KEY (file_path, key)\n                )\n                ')
            conn.execute('INSERT INTO translations VALUES (?, ?, ?, ?, ?, ?, ?, ?)', ('test_l_english.yml', 'b_x_article', '0', 'the ', 'h1', '这 ', 'success', 1))
            conn.execute('INSERT INTO translations VALUES (?, ?, ?, ?, ?, ?, ?, ?)', ('test_l_english.yml', 'b_x', '0', 'X', 'h2', '某地', 'success', 0))
            conn.commit()
            conn.close()
            output_root = root / 'out'
            output_root.mkdir()
            out_file = output_root / 'test_l_simp_chinese.yml'
            out_file.write_text('l_simp_chinese:\n b_x:0: "某地"\n b_x_article:0: "这 "\n', encoding='utf-8-sig')
            first = apply_translation_rules.apply_rules(db_path, output_root)
            assert first['matched_rows'] == 1
            assert first['changed_rows'] == 1
            assert first['files_patched'] == 1
            conn = sqlite3.connect(db_path)
            text, status = conn.execute("SELECT translated_text, status FROM translations WHERE key='b_x_article'").fetchone()
            conn.close()
            assert (text, status) == ('$articleblank_article$', 'success')
            yml = out_file.read_text(encoding='utf-8-sig')
            assert ' b_x_article:0 "$articleblank_article$"' in yml
            assert ' b_x:0: "某地"' in yml
            second = apply_translation_rules.apply_rules(db_path, output_root)
            assert second['changed_rows'] == 0
            assert second['unchanged_rows'] == 1
            assert out_file.read_text(encoding='utf-8-sig') == yml

    def test_apply_rules_uses_official_reference_for_structural_keys(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / 'cache.db'
            conn = sqlite3.connect(db_path)
            conn.execute('\n                CREATE TABLE translations (\n                    file_path TEXT, key TEXT, version TEXT, source_text TEXT, source_hash TEXT,\n                    translated_text TEXT, status TEXT, retry_count INTEGER DEFAULT 0,\n                    PRIMARY KEY (file_path, key)\n                )\n                ')
            conn.execute('INSERT INTO translations VALUES (?, ?, ?, ?, ?, ?, ?, ?)', ('test_l_english.yml', 'dynnp_ap', '0', 'ap ', 'h1', 'ap ', 'success', 0))
            conn.commit()
            conn.close()
            reference = translation_rules.ReferenceIndex(en={'dynnp_ap': 'ap '}, cn={'dynnp_ap': '阿普· '})
            result = apply_translation_rules.apply_rules(db_path, root / 'out', reference=reference)
            assert result['reference_loaded']
            assert result['changed_rows'] == 1
            conn = sqlite3.connect(db_path)
            text = conn.execute("SELECT translated_text FROM translations WHERE key='dynnp_ap'").fetchone()[0]
            conn.close()
            assert text == '阿普· '

class TestContextualRetranslate:

    def _make_db(self, db_path: Path) -> None:
        conn = sqlite3.connect(db_path)
        conn.execute('\n            CREATE TABLE translations (\n                file_path TEXT, key TEXT, version TEXT, source_text TEXT, source_hash TEXT,\n                translated_text TEXT, status TEXT, retry_count INTEGER DEFAULT 0,\n                PRIMARY KEY (file_path, key)\n            )\n            ')
        rows = [('test_l_english.yml', 'dynn_You', 'You', '尤'), ('test_l_english.yml', 'b_you', 'You', '攸县'), ('test_l_english.yml', 'a_article', 'the ', '$articleblank_article$'), ('test_l_english.yml', 'b_article', 'the ', '$articleblank_article$'), ('test_l_english.yml', 'dynnp_avjo', 'Avjo ', 'Avjo ')]
        for file_path, key, source, text in rows:
            conn.execute("INSERT INTO translations VALUES (?, ?, ?, ?, ?, ?, 'success', 0)", (file_path, key, '0', source, apply_results.compute_hash(source), text))
        conn.commit()
        conn.close()

    def test_normalize_spacing_mirrors_source_whitespace(self) -> None:
        assert retranslate_unresolved_shared_sources.normalize_spacing(' Augousta', '奥古斯塔') == ' 奥古斯塔'
        assert retranslate_unresolved_shared_sources.normalize_spacing('ap ', '阿普· ') == '阿普· '
        assert retranslate_unresolved_shared_sources.normalize_spacing('fi', '菲') == '菲'

    def test_chunk_targets_keeps_same_source_together(self) -> None:
        targets = [{'source_text': s} for s in ['A', 'A', 'A', 'B', 'B', 'C', 'D', 'D']]
        chunks = retranslate_unresolved_shared_sources.chunk_targets(targets, 3)
        groups = [[t['source_text'] for _, t in chunk] for chunk in chunks]
        assert groups == [['A', 'A', 'A'], ['B', 'B', 'C'], ['D', 'D']]

    def test_collect_apply_and_skip_logged(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / 'cache.db'
            self._make_db(db_path)
            output_root = root / 'out'
            output_root.mkdir()
            out_file = output_root / 'test_l_simp_chinese.yml'
            out_file.write_text('l_simp_chinese:\n dynn_You:0 "尤"\n b_you:0 "攸县"\n a_article:0 "$articleblank_article$"\n b_article:0 "$articleblank_article$"\n', encoding='utf-8-sig')
            targets, skipped = retranslate_unresolved_shared_sources.collect_targets(db_path, None)
            assert {t['key'] for t in targets} == {'dynn_You', 'b_you'}
            assert {t['bucket'] for t in targets} == {'function_word_homonym'}
            assert skipped == 0
            target = next((t for t in targets if t['key'] == 'dynn_You'))
            accepted = [{**target, 'new_text': '你'}]
            applied = retranslate_unresolved_shared_sources.apply_retranslation_results(db_path, output_root, accepted, 'test-model')
            assert applied['rows_updated'] == 1
            assert applied['files_patched'] == 1
            conn = sqlite3.connect(db_path)
            text = conn.execute("SELECT translated_text FROM translations WHERE key='dynn_You'").fetchone()[0]
            log_count = conn.execute('SELECT COUNT(*) FROM retranslation_log').fetchone()[0]
            conn.close()
            assert text == '你'
            assert log_count == 1
            assert ' dynn_You:0 "你"' in out_file.read_text(encoding='utf-8-sig')
            targets2, skipped2 = retranslate_unresolved_shared_sources.collect_targets(db_path, None)
            assert [t['key'] for t in targets2] == ['b_you']
            assert skipped2 == 1
            targets3, skipped3 = retranslate_unresolved_shared_sources.collect_targets(db_path, None, force=True)
            assert len(targets3) == 2
            assert skipped3 == 0
            targets4, _ = retranslate_unresolved_shared_sources.collect_targets(db_path, None, include_untranslated_structural=True)
            assert {t['key'] for t in targets4} == {'b_you', 'dynnp_avjo'}
            assert next((t for t in targets4 if t['key'] == 'dynnp_avjo'))['bucket'] == 'name_particle'

class TestQualityAudit:

    def test_offline_audit_flags_known_patterns(self) -> None:

        def row(file_path: str, key: str, source: str, translation: str, status: str='success') -> dict:
            return {'file_path': file_path, 'key': key, 'source_text': source, 'translated_text': translation, 'status': status}
        rows = [row('t.yml', 'k_isauria_adj', 'Isaurian', '将我们最高等级头衔下的所有头衔分封给当地人民中的新领主。'), row('t.yml', 'k_form_a', 'Form it', '组建它'), row('t.yml', 'k_form_b', 'Form it', '组建它'), row('t.yml', 'k_form_c', 'Form it', '创建它'), row('t.yml', 'c_fes', 'Fes', 'Fes'), row('t.yml', 'dynn_mac', "Mac a'Phearsain", "Mac a'Phearsain"), row('t.yml', 'k_plain', 'Hello there', '你好，朋友'), row('t.yml', 'k_token', '$VALUE$', '$VALUE$'), row('t.yml', 'k_blank', 'the ', '$articleblank_article$')]
        audit = quality_audit.offline_audit(rows, None)
        assert audit['misaligned_rows'] == 1
        assert {r['key'] for r in audit['misaligned']} == {'k_isauria_adj'}
        assert audit['inconsistent_source_types'] == 1
        assert audit['inconsistent_rows'] == 3
        assert [r['key'] for r in audit['minority']] == ['k_form_c']
        assert audit['minority'][0]['majority_translation'] == '组建它'
        assert audit['identity_rows'] == 2
        assert audit['identity_function_word_rows'] == 1
        assert audit['fallback_rows'] == 0

    def test_run_judge_concurrency_checkpoint_and_resume_with_fake_calls(self) -> None:
        import argparse
        import contextlib
        import io
        import os
        rows = []
        for i in range(6):
            bad = i % 2 == 1
            rows.append({'file_path': 't.yml', 'key': f'key_bad_{i}' if bad else f'key_ok_{i}', 'source_text': 'Bad thing' if bad else 'Good thing', 'translated_text': '坏东西' if bad else '好东西', 'status': 'success'})
        detect_calls: list[int] = []
        fix_calls: list[int] = []

        def fake_detect(client, model, payload):
            items = json.loads(payload)
            detect_calls.append(len(items))
            out = [{'id': it['id'], 'score': 2 if it['key'].startswith('key_bad') else 5, 'issues': ['mistranslation'] if it['key'].startswith('key_bad') else ['none']} for it in items]
            return (json.dumps(out), 100, 50)

        def fake_fix(client, model, payload):
            items = json.loads(payload)
            fix_calls.append(len(items))
            return (json.dumps([{'id': it['id'], 'corrected': '坏家伙'} for it in items]), 80, 30)
        with tempfile.TemporaryDirectory() as tmp:
            args = argparse.Namespace(judge_sample=4, judge_csv=None, seed=1, model='fake-model', chunk_size=2, concurrency=2, dry_run=False, max_cost_usd=1.0, no_resume=False, output_dir=Path(tmp))
            with mock.patch.dict(os.environ, {'GEMINI_API_KEY': 'dummy'}), mock.patch.object(quality_audit, 'call_detect', fake_detect), mock.patch.object(quality_audit, 'call_fix', fake_fix), contextlib.redirect_stdout(io.StringIO()):
                assert quality_audit.run_judge(args, rows, None) == 0
                judged = quality_audit._read_jsonl(Path(tmp) / 'judge_sample4_seed1_fake-model.jsonl')
                assert len(judged) == 4
                bad = [j for j in judged if j['key'].startswith('key_bad')]
                assert all((j['corrected'] == '坏家伙' and j['corrected_valid'] for j in bad))
                first_detect = sum(detect_calls)
                first_fix = sum(fix_calls)
                assert first_detect == 4
                assert first_fix == len(bad)
                bad_chunks = (len(bad) + 1) // 2
                expected_in = 100 * 2 + 80 * bad_chunks
                expected_out = 50 * 2 + 30 * bad_chunks
                summary = json.loads((Path(tmp) / 'judge_sample4_seed1_fake-model.json').read_text(encoding='utf-8'))
                assert summary['prompt_tokens'] == expected_in
                assert summary['output_tokens'] == expected_out
                assert quality_audit.run_judge(args, rows, None) == 0
                assert sum(detect_calls) == first_detect
                assert sum(fix_calls) == first_fix
                summary2 = json.loads((Path(tmp) / 'judge_sample4_seed1_fake-model.json').read_text(encoding='utf-8'))
                assert summary2['prompt_tokens'] == expected_in
                assert summary2['output_tokens'] == expected_out
                assert summary2['reused_rows'] == 4

    def test_judge_item_includes_official_cn_only_when_source_matches(self) -> None:
        reference = translation_rules.ReferenceIndex(en={'title_x': 'Count', 'title_y': 'Duke'}, cn={'title_x': '伯爵', 'title_y': '公爵'})
        match = quality_audit.build_judge_item(0, {'file_path': 'f.yml', 'key': 'title_x', 'source_text': 'Count', 'translated_text': '伯爵领'}, reference)
        assert match['official_cn'] == '伯爵'
        differ = quality_audit.build_judge_item(0, {'file_path': 'f.yml', 'key': 'title_y', 'source_text': 'Count', 'translated_text': '伯爵领'}, reference)
        assert 'official_cn' not in differ

class TestQualityFix:

    def test_apply_fixes_filters_and_is_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / 'cache.db'
            conn = sqlite3.connect(db_path)
            conn.execute('\n                CREATE TABLE translations (\n                    file_path TEXT, key TEXT, version TEXT, source_text TEXT, source_hash TEXT,\n                    translated_text TEXT, status TEXT, retry_count INTEGER DEFAULT 0,\n                    PRIMARY KEY (file_path, key)\n                )\n                ')
            rows = [('test_l_english.yml', 'key_fix', 'Count', '伯爵领'), ('test_l_english.yml', 'key_minor', 'Dynasty', '朝代'), ('test_l_english.yml', 'key_same', 'Duke', '公爵'), ('test_l_english.yml', 'key_invalid', 'Hello #EMP all#!', '你好 全部'), ('test_l_english.yml', 'key_stale', 'King', '国王'), ('test_l_english.yml', 'key_empty', 'Queen', '王后')]
            for file_path, key, source, text in rows:
                conn.execute("INSERT INTO translations VALUES (?, ?, ?, ?, ?, ?, 'success', 0)", (file_path, key, '0', source, apply_results.compute_hash(source), text))
            conn.commit()
            conn.close()
            output_root = root / 'out'
            output_root.mkdir()
            out_file = output_root / 'test_l_simp_chinese.yml'
            out_file.write_text('l_simp_chinese:\n key_fix:0 "伯爵领"\n key_minor:0 "朝代"\n key_same:0 "公爵"\n key_invalid:0 "你好 全部"\n key_stale:0 "国王"\n key_empty:0 "王后"\n', encoding='utf-8-sig')
            items = [{'file_path': 'test_l_english.yml', 'key': 'key_fix', 'source_text': 'Count', 'translated_text': '伯爵领', 'score': 1, 'issues': ['mistranslation'], 'corrected': '伯爵'}, {'file_path': 'test_l_english.yml', 'key': 'key_minor', 'source_text': 'Dynasty', 'translated_text': '朝代', 'score': 3, 'issues': ['term'], 'corrected': '王朝'}, {'file_path': 'test_l_english.yml', 'key': 'key_same', 'source_text': 'Duke', 'translated_text': '公爵', 'score': 2, 'issues': ['term'], 'corrected': '公爵'}, {'file_path': 'test_l_english.yml', 'key': 'key_invalid', 'source_text': 'Hello #EMP all#!', 'translated_text': '你好 全部', 'score': 1, 'issues': ['token_broken'], 'corrected': '你好'}, {'file_path': 'test_l_english.yml', 'key': 'key_stale', 'source_text': 'Emperor', 'translated_text': '国王', 'score': 1, 'issues': ['mistranslation'], 'corrected': '皇帝'}, {'file_path': 'test_l_english.yml', 'key': 'key_empty', 'source_text': 'Queen', 'translated_text': '王后', 'score': 2, 'issues': ['term'], 'corrected': ''}]
            result = quality_fix.apply_fixes(db_path, output_root, items, max_score=2, model='test-model')
            counts = result['counts']
            assert counts['to_apply'] == 1
            assert counts['pending_review'] == 1
            assert counts['skipped_invalid'] == 1
            assert counts['skipped_stale_source'] == 1
            assert counts['skipped_unchanged'] == 1
            assert counts['skipped_empty_correction'] == 1
            assert [p['key'] for p in result['pending_review']] == ['key_minor']
            conn = sqlite3.connect(db_path)
            fixed = conn.execute("SELECT translated_text FROM translations WHERE key='key_fix'").fetchone()[0]
            minority = conn.execute("SELECT translated_text FROM translations WHERE key='key_minor'").fetchone()[0]
            log_rows = conn.execute('SELECT key, old_text, new_text, score FROM quality_fix_log').fetchall()
            conn.close()
            assert fixed == '伯爵'
            assert minority == '朝代'
            assert log_rows == [('key_fix', '伯爵领', '伯爵', 1)]
            yml = out_file.read_text(encoding='utf-8-sig')
            assert ' key_fix:0 "伯爵"' in yml
            assert ' key_minor:0 "朝代"' in yml
            second = quality_fix.apply_fixes(db_path, output_root, items, max_score=2, model='test-model')
            assert second['counts']['to_apply'] == 0

class TestQualityFixJournalGuard:

    def test_journal_events_are_not_treated_as_judgements(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            audit_dir = Path(tmp)
            final = audit_dir / 'judge_x_fake-model.jsonl'
            journal = audit_dir / 'judge_x_fake-model.journal.jsonl'
            record = {'file_path': 't.yml', 'key': 'k', 'source_text': 'S', 'translated_text': '旧', 'score': 3, 'issues': ['term'], 'corrected': '新', 'corrected_valid': True}
            final.write_text(json.dumps(record, ensure_ascii=False) + '\n', encoding='utf-8')
            journal.write_text(json.dumps({'type': 'fix', 'file_path': 't.yml', 'key': 'k', 'source_text': 'S', 'corrected': '新', 'corrected_valid': True}, ensure_ascii=False) + '\n', encoding='utf-8')
            items = quality_fix.load_judgements([journal, final])
            assert len(items) == 1
            assert items[0]['score'] == 3
            db_path = audit_dir / 'cache.db'
            conn = sqlite3.connect(db_path)
            conn.execute('\n                CREATE TABLE translations (\n                    file_path TEXT, key TEXT, version TEXT, source_text TEXT, source_hash TEXT,\n                    translated_text TEXT, status TEXT, retry_count INTEGER DEFAULT 0,\n                    PRIMARY KEY (file_path, key)\n                )\n                ')
            conn.execute("INSERT INTO translations VALUES ('t.yml', 'k', '0', 'S', ?, '旧', 'success', 0)", (apply_results.compute_hash('S'),))
            conn.commit()
            conn.close()
            import contextlib
            import io
            buffer = io.StringIO()
            with contextlib.redirect_stdout(buffer):
                rc = quality_fix.main(['--audit-dir', str(audit_dir), '--db-path', str(db_path), '--output-root', str(audit_dir / 'out'), '--report-dir', str(audit_dir / 'report')])
            assert rc == 0
            output = buffer.getvalue()
            assert '(1 items)' in output
            assert 'to_apply=0' in output
            conn = sqlite3.connect(db_path)
            text = conn.execute("SELECT translated_text FROM translations WHERE key='k'").fetchone()[0]
            conn.close()
            assert text == '旧'

class TestQualityStatus:

    def test_collect_status_counts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / 'cache.db'
            conn = sqlite3.connect(db_path)
            conn.execute('\n                CREATE TABLE translations (\n                    file_path TEXT, key TEXT, version TEXT, source_text TEXT, source_hash TEXT,\n                    translated_text TEXT, status TEXT, retry_count INTEGER DEFAULT 0,\n                    PRIMARY KEY (file_path, key)\n                )\n                ')
            rows = [('t.yml', 'a_article', 'the ', '$articleblank_article$', 'success'), ('t.yml', 'dynnp_ap', 'ap ', '阿普· ', 'success'), ('t.yml', 'plain', 'Hello', '你好', 'success'), ('t.yml', 'bad', 'Hello', 'Hello', 'fallback')]
            for fp, key, source, text, status in rows:
                conn.execute("INSERT INTO translations VALUES (?, ?, '0', ?, 'h', ?, ?, 0)", (fp, key, source, text, status))
            conn.commit()
            conn.close()
            audit_dir = root / 'audit'
            fix_dir = root / 'fix'
            audit_dir.mkdir()
            fix_dir.mkdir()
            (audit_dir / 'high_suspicion_rows.csv').write_text('file_path,key\nt.yml,plain\nt.yml,dynnp_ap\n', encoding='utf-8-sig')
            (audit_dir / 'judge_x_model.jsonl').write_text(json.dumps({'file_path': 't.yml', 'key': 'plain', 'source_text': 'Hello', 'score': 5, 'issues': []}) + '\n', encoding='utf-8')
            (audit_dir / 'judge_x_model.journal.jsonl').write_text(json.dumps({'type': 'fix', 'file_path': 't.yml', 'key': 'dynnp_ap'}) + '\n', encoding='utf-8')
            (fix_dir / 'pending_review.csv').write_text('file_path,key\na,b\nc,d\n', encoding='utf-8-sig')
            (fix_dir / 'reverted.jsonl').write_text('{}\n{}\n{}\n', encoding='utf-8')
            reference = translation_rules.ReferenceIndex(en={'dynnp_ap': 'ap '}, cn={'dynnp_ap': '阿普· '})
            status = quality_status.collect_status(db_path, audit_dir, fix_dir, reference)
            assert status['article_rule'] == 1
            assert status['official_reference_rule'] == 1
            assert status['fixed_unique'] == 2
            assert status['high_suspicion_rows'] == 2
            assert status['high_suspicion_judged'] == 1
            assert status['high_suspicion_unjudged'] == 1
            assert status['pending_review'] == 2
            assert status['reverted'] == 3
            assert status['db_success'] == 3
            assert status['db_fallback'] == 1

class TestJobStore:

    def test_create_update_and_active_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / 'cache.db'
            job_store.create_job(db_path, 'batches/1', 'gemini-3.1-flash-lite', chunk_count=2, row_count=10)
            active = job_store.get_active_jobs(db_path)
            assert len(active) == 1
            assert active[0]['job_id'] == 'batches/1'
            job_store.update_job(db_path, 'batches/1', status='SUCCEEDED', prompt_tokens=100, output_tokens=50)
            assert job_store.get_active_jobs(db_path) == []
            job = job_store.get_job(db_path, 'batches/1')
            assert job['status'] == 'SUCCEEDED'
            assert job['prompt_tokens'] == 100

    def test_estimate_cost_includes_limits(self) -> None:
        estimate = job_store.estimate_cost([1000, 1000], 1000, 'gemini-3.1-flash-lite')
        assert estimate['prompt_tokens'] > 0
        assert estimate['output_tokens'] > 0
        assert estimate['cost_usd'] > 0
