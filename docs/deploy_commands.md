# Activate the virtual environment and navigate to the project directory
PC:    cd ~/code/RoboJuDo && source .venv/bin/activate
ROBOT: source ~/python/venv_robojudo_311/bin/activate
cd code/Robojudo....

# Tracker policy

## sim2sim
python scripts/run_tracker_pipeline.py -c g1_protomotions_tracker  --motion-path assets/motions/g1/_.pt --motion-index 0

## sim2real
python scripts/run_tracker_pipeline.py -c g1_protomotions_tracker_real  --motion-path assets/motions/g1/g1_bones_seed_selection.pt --motion-index 0

# sim2real Box packing policy
python scripts/run_tracker_pipeline.py -c g1_protomotions_tracker \
--onnx-path assets/models/g1/protomotions_ft_largebox_sbto_v1/unified_pipeline.onnx \
--motion-path assets/motions/g1/protomotions_ft_largebox_sbto_v1/largebox_sbto_v1.pt --motion-index 9 (9,11,45,60)

# Loco + Tracker

## sim2sim
python scripts/run_tracker_pipeline.py -c g1_locomimic_protomotions --motion-path assets/motions/g1/g1_bones_seed_selection.pt

# sim2real
python scripts/run_tracker_pipeline.py -c g1_locomimic_protomotions_real --motion-path assets/motions/g1/g1_bones_seed_selection.pt
