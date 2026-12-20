# Domain Writing Patterns: AI Infra / LLM & Embodied AI

Use these domain-specific first-principles lenses to ensure every AI Infra or Embodied AI article reflects deep systems engineering rather than surface-level model summaries.

---

## 1. AI Infra / LLM Systems Blueprint

### Core Physical Tensions to Anchor Every Article
Before naming a paper or framework (`vLLM`, `SGLang`, `veRL`, `FlashInfer`, `Mooncake`, `DeepEP`), ground the problem in one or more hardware/mathematical invariants:
- **Arithmetic Intensity & Roofline**: Compute-bound (Prefill / large-batch GEMM) vs. Memory-Bandwidth-bound (Decode / small-batch MoE) vs. Launch-Tax-bound (eager Python / WSL2 / small models).
- **Memory Hierarchy & Fragmentation**: HBM → Peer NVLink → Host DRAM / Unified Memory → NVMe / RDMA (`3FS`, `LMCache`, `Mooncake`); block-size alignment vs. internal fragmentation vs. Prefix Cache hit boundary.
- **Train-Infer Boundary & Precision Physics**: `FP32` vs. `FP16` (10-bit mantissa) vs. `BF16` (7-bit mantissa) vs. `FP8`; why heterogeneous kernels (Decode vs. Training SDPA) produce tail logprob divergence and require TIS / ratio-drift guards.
- **RLVR / Post-Training Throughput Economics**: Rollout wall-clock dominance, zero-variance dead groups (`skip_zero_variance`), weight-resharding stalls, and equal-time-budget accuracy (`Pass@k` / `Maj@k`) rather than raw tok/s alone.
- **System-1 vs. System-2 Compute Allocation**: Zero-decode discriminative/set-attention routing (`NanoJev`, calibrated cascades) vs. autoregressive chain-of-thought + deterministic search shells.

### Mandatory Checklist for AI Infra Empirical Posts
- [ ] Hardware & runtime baseline recorded (GPU/SoC, VRAM/Unified RAM, OS/WSL2, PyTorch/CUDA/Metal version, dtype).
- [ ] Every speedup states **exact baseline**, **batch size / context length / group size**, and **parity check** (`max_abs_diff` or exact token match).
- [ ] At least one **honest negative or boundary result** (e.g., where an optimization loses at `B=1`, short prompts, or high launch tax).
- [ ] Explicit mapping table: *Single-node / lab implementation* ↔ *Cluster-scale production gap*.
- [ ] Multi-point numeric tables accompanied by at least one quantitative chart (scaling curve, Pareto frontier, or Roofline plot).

---

## 2. Embodied AI (具身智能) Systems Blueprint

Approach Embodied AI through the author's asymmetric strengths: **Systems / Real-Time Scheduling + Multimodal Data Infra + Fast-Slow Inference + GPU Simulation**.

### Four High-Leverage Angles (Avoid Generic VLA Paper Recaps)
1. **Dual-System Control Architecture (System-2 VLM × System-1 Action Expert)**
   - Frame around **frequency mismatch & latency jitter**: slow semantic planner (`5–10 Hz`, VLM / reasoning) vs. fast motor controller (`50–200 Hz`, Diffusion / Flow Matching / Action Chunking).
   - Inspect asynchronous handoff queues, action-chunk blending / temporal ensembling, stale-observation compensation, and safety-supervisor overrides (deterministic control shell wrapping neural intuition).
2. **Embodied Data Infra ("Lakehouse for Robotics")**
   - Frame around **multimodal episode I/O physics**: multi-camera RGB-D video (keyframe GOP seek cost vs. random frame sampling), high-frequency proprioception/force-torque streams, clock-drift time alignment, and storage formats (`LeRobot Parquet+MP4`, `RLDS`, `ROS 2 MCAP`, `Lance/BlobRef`).
   - Show how OLAP/Data-Infra techniques (columnar projection, hardware decode offload, streaming backpressure, episode deduplication & failure-trajectory filtering) directly solve training GPU starvation.
3. **Real-Time Middleware & Edge VLA Inference**
   - Frame around **deterministic tail latency (WCET / P99.9)**: why dynamic memory allocation, Python GIL, GC pauses, or variable-shape KV reallocation break a 100 Hz control loop.
   - Trace zero-copy shared-memory IPC (`ROS 2` / `Zenoh` / `Iceoryx2`), Linux real-time primitives (`PREEMPT_RT`, `sched_ext`, CPU pinning, `rseq`), and static-graph quantized edge inference (CUDA Graph / TensorRT / Apple Silicon / Jetson).
4. **GPU-Parallel Physics Simulation, World Models & Sim2Real Controlled Ablations**
   - Frame around **vectorized execution analogy**: how `MuJoCo MJX` / `Isaac Lab` / `Genesis` / `ManiSkill3` run 4,096 environments in lockstep on one GPU (structural kinship to vectorized OLAP execution and SIMD/SIMT warp divergence).
   - Treat Sim2Real transfer as a **controlled isolation experiment**: actuator latency, friction/contact stiffness, domain randomization, visual distribution shift, and quantitative success-rate ablations.

### Mandatory Checklist for Embodied AI Posts
- [ ] Explicit **frequency & latency budget** (sensor capture → preprocess → VLM/policy inference → action chunking → low-level PD/impedance control).
- [ ] Explicit **data representation & I/O unit** (DOF, control Hz, camera resolution/FPS, episode length, storage bytes/min).
- [ ] Clear separation between **simulation verification**, **offline dataset replay**, and **real-robot physical execution** — never blur sim metrics into real-world claims.
- [ ] Concrete failure modes (contact instability, OOD visual drift, latency-induced oscillation, compounding open-loop error).
