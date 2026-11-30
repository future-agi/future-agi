"""Synthetic config-policy checks. No model loader, files, or network needed."""

import json
import unittest

from app.utils.request_params import (
    RequestParamsError,
    check_model_config,
    check_sbert_config,
    is_model_config,
)


class ModelConfigPolicyTests(unittest.TestCase):
    def test_loader_arguments_are_not_extensible_by_the_model(self):
        for group in ("model_args", "tokenizer_args", "config_args"):
            for args in ({"unreviewed_option": False}, None, [], "", 0):
                with (
                    self.subTest(group=group, args=args),
                    self.assertRaises(RequestParamsError),
                ):
                    check_sbert_config(json.dumps({group: args}))

    def test_empty_loader_args_and_standard_sentence_settings(self):
        check_sbert_config(
            json.dumps(
                {
                    "model_args": {},
                    "tokenizer_args": {},
                    "config_args": {},
                    "max_seq_length": 128,
                    "do_lower_case": True,
                }
            )
        )

    def test_versioned_configs_at_any_depth(self):
        for name in ("config.1.0.json", "encoder/config.2.json", "module/config.json"):
            with self.subTest(name=name):
                self.assertTrue(is_model_config(name))
        for name in ("training.json", "tokenizer.json", "config.json.txt"):
            with self.subTest(name=name):
                self.assertFalse(is_model_config(name))

    def test_forbidden_keys_are_individually_sufficient(self):
        for key, value in (
            ("configuration_files", []),
            ("auto_map", None),
            ("backbone", None),
            ("use_pretrained_backbone", False),
            ("backbone_config", "example"),
            ("backbone_config", {"_name_or_path": "example"}),
            ("trust_remote_code", "yes"),
        ):
            with (
                self.subTest(key=key, value=value),
                self.assertRaises(RequestParamsError),
            ):
                check_model_config(json.dumps({"layers": [{key: value}]}))

    def test_plain_inline_config_is_accepted(self):
        check_model_config(
            json.dumps(
                {
                    "model_type": "bert",
                    "trust_remote_code": False,
                    "backbone_config": {"hidden_size": 32},
                }
            )
        )
