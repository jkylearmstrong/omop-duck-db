# Training image of the stay reader for the DGX Spark: the vLLM image that ran the per-patient agent test (CUDA torch and transformers for arm64),
# plus the LoRA library. torch and transformers stay as they are.
#   docker build -t stay-reader:1 scripts/validation/stay_reader
FROM vllm/vllm-openai:v0.28.0
RUN python3 -m pip install --no-cache-dir --no-deps peft==0.22.0 accelerate==1.16.0 \
 && python3 -c "import torch, transformers, peft, accelerate, safetensors; print(torch.__version__, transformers.__version__, peft.__version__)"
ENTRYPOINT ["python3"]
