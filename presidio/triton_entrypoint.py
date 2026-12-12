"""Verify immutable ONNX bytes, generate bounded CPU config, run Triton."""
import hashlib
import os
from pathlib import Path
import re

from onnx_artifact import load_export_manifest
from model_artifact import load_manifest
from model_contract import SEQUENCE_LENGTH, parse_dynamic_padding


def configure(root=Path('/models')):
    directory = root / 'tiny2'
    source = load_manifest(Path(__file__).with_name('model_manifest.json'))
    manifest = load_export_manifest(directory / 'export-manifest.json', source)
    graph = directory / '1/model.onnx'
    digest = hashlib.sha256()
    with graph.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(block)
    if digest.hexdigest() != manifest.get('onnx_sha256'):
        raise ValueError('ONNX checksum mismatch')
    dynamic_sequence = bool(manifest.get('dynamic_sequence', False))
    dynamic_padding = parse_dynamic_padding()
    if dynamic_padding and not dynamic_sequence:
        raise ValueError('Dynamic padding requires an ONNX export with dynamic sequence axis')
    instances = int(os.getenv('TRITON_MODEL_INSTANCES', '2'))
    if not 1 <= instances <= 32:
        raise ValueError('TRITON_MODEL_INSTANCES must be between 1 and 32')
    parameters = []
    for key in ['source_model_sha256', 'tokenizer_sha256', 'label_contract_sha256', 'onnx_sha256']:
        value = manifest.get(key, '')
        if not isinstance(value, str) or not re.fullmatch(r'[0-9a-f]{64}', value):
            raise ValueError('Invalid export identity')
        parameters.append(f'parameters {{ key: "{key}" value: {{ string_value: "{value}" }} }}')
    parameters += ['parameters { key: "precision" value: { string_value: "fp32" } }',
                   'parameters { key: "model_profile" value: { string_value: "tiny2" } }']
    # Match the exported ONNX graph's sequence axis: a dynamic-axis graph requires
    # dims: [-1] in config.pbtxt and serves both dynamic buckets and fixed-length fallback.
    seq_dim = -1 if dynamic_sequence else SEQUENCE_LENGTH
    # With dims: [-1], Triton dynamic_batching groups only requests sharing the
    # same sequence length and dispatches mismatched lengths in separate batches.
    config = f'''name: "tiny2"
backend: "onnxruntime"
max_batch_size: 32
version_policy {{ specific {{ versions: [1] }} }}
input [
 {{ name: "input_ids" data_type: TYPE_INT64 dims: [{seq_dim}] }},
 {{ name: "attention_mask" data_type: TYPE_INT64 dims: [{seq_dim}] }},
 {{ name: "token_type_ids" data_type: TYPE_INT64 dims: [{seq_dim}] }}
]
output [ {{ name: "logits" data_type: TYPE_FP32 dims: [{seq_dim}, 17] }} ]
parameters {{ key: "intra_op_thread_count" value: {{ string_value: "1" }} }}
parameters {{ key: "inter_op_thread_count" value: {{ string_value: "1" }} }}
parameters {{ key: "execution_mode" value: {{ string_value: "0" }} }}
dynamic_batching {{
 max_queue_delay_microseconds: 1000
 default_queue_policy {{
  timeout_action: REJECT
  default_timeout_microseconds: 60000000
  max_queue_size: 64
  allow_timeout_override: true
 }}
}}
'''
    config += f'instance_group [ {{ count: {instances} kind: KIND_CPU }} ]\n'
    (directory / 'config.pbtxt').write_text(config + '\n'.join(parameters) + '\n')


if __name__ == '__main__':
    configure()
    os.execvp('tritonserver', ['tritonserver', '--model-repository=/models',
              '--model-control-mode=none', '--disable-auto-complete-config',
              '--allow-gpu-metrics=false', '--allow-grpc=false'])
