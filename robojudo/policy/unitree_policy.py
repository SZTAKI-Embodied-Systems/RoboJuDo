import numpy as np
import onnxruntime as ort

from robojudo.environment.utils.mujoco_viz import MujocoVisualizer
from robojudo.policy import Policy, policy_registry
from robojudo.policy.policy_cfgs import MjLabLocoPolicyCfg, UnitreePolicyCfg, UnitreeWoGaitPolicyCfg
from robojudo.tools.tool_cfgs import DoFConfig
from robojudo.utils.util_func import command_remap, get_gravity_orientation


@policy_registry.register
class UnitreePolicy(Policy):
    cfg_policy: UnitreePolicyCfg

    _LOCO_KEYS = frozenset("wsadeq")  # keyboard keys with held state: move (w/s/a/d) and turn (q/e)

    def __init__(self, cfg_policy, device):
        super().__init__(cfg_policy=cfg_policy, device=device)

        self.obs_scales = self.cfg_policy.obs_scales
        self.max_cmd = self.cfg_policy.max_cmd
        self.commands_map = self.cfg_policy.commands_map
        self._held_keys: set[str] = set()  # keyboard keys currently held (survives steps without key events)

        self.reset()

    def reset(self):
        self.timestep: int = 0

        self._init_history(np.zeros(self.history_obs_size))

    def post_step_callback(self, commands=None):
        self.timestep += 1

    def _get_phase(self):
        cycle_time = 0.8
        phase = self.timestep * self.dt / cycle_time
        return phase

    def _get_commands(self, ctrl_data):
        commands = np.zeros(3)
        for key in ctrl_data.keys():
            if key in ["JoystickCtrl", "UnitreeCtrl"]:
                axes = ctrl_data[key]["axes"]
                lx, ly, rx, ry = axes["LeftX"], axes["LeftY"], axes["RightX"], axes["RightY"]

                commands[0] = command_remap(ly, self.commands_map[0])
                commands[1] = command_remap(lx, self.commands_map[1])
                commands[2] = command_remap(rx, self.commands_map[2])
                break
            if key in ["KeyboardCtrl"]:
                # Track held keys: key auto-repeat is slower than the control rate, so events alone
                # would make the command flicker between full and zero.
                for event in ctrl_data[key]["keyboard_event"]:
                    if event["type"] == "keyboard":
                        name = event["name"].lower() if len(event["name"]) == 1 else event["name"]
                        if name not in self._LOCO_KEYS:
                            continue  # other keys (mode switches etc.) stay one-shot triggers handled by KeyboardCtrl
                        if event["pressed"]:
                            self._held_keys.add(name)
                        else:
                            self._held_keys.discard(name)

                def axis(pos: str, neg: str) -> float:
                    return 1.5 * (pos in self._held_keys) - 1.5 * (neg in self._held_keys)

                commands[0] = command_remap(axis("w", "s"), self.commands_map[0])
                commands[1] = command_remap(axis("d", "a"), self.commands_map[1])
                commands[2] = command_remap(axis("e", "q"), self.commands_map[2])
                break
        return commands

    def get_observation(self, env_data, ctrl_data):
        phase = self._get_phase()
        commands = self._get_commands(ctrl_data)

        sin_pos = [np.sin(2 * np.pi * phase)]
        cos_pos = [np.cos(2 * np.pi * phase)]

        gravity_orientation = get_gravity_orientation(env_data.base_quat)
        obs = np.concatenate(
            [
                env_data.base_ang_vel * self.obs_scales.ang_vel,
                gravity_orientation,
                commands * self.obs_scales.command * self.max_cmd,
                env_data.dof_pos - self.default_dof_pos,
                env_data.dof_vel * self.obs_scales.dof_vel,
                self.last_action,
                sin_pos,
                cos_pos,
            ]
        )

        extras = {
            "phase": phase,
            "commands": commands,
        }
        return obs, extras

    def debug_viz(self, visualizer: MujocoVisualizer, env_data, ctrl_data, extras):
        base_pos = env_data["base_pos"]
        base_quat = env_data["base_quat"]
        command_x = extras["commands"][0]
        command_y = extras["commands"][1]
        command_yaw = extras["commands"][2]

        visualizer.draw_arrow(
            base_pos,
            base_quat,
            [command_x, 0, 0],
            color=[1, 0, 0, 1],
            scale=2,
            horizontal_only=True,
            id=0,
        )
        visualizer.draw_arrow(
            base_pos,
            base_quat,
            [0, command_y, 0],
            color=[0, 1, 0, 1],
            scale=2,
            horizontal_only=True,
            id=1,
        )
        # turn command: same origin as the move arrows, points left for positive yaw, thicker, half the length of the
        # vy arrow for the same value
        visualizer.draw_arrow(
            base_pos,
            base_quat,
            [0, command_yaw, 0],
            color=[0, 0, 1, 1],
            scale=0.75,
            horizontal_only=True,
            id=2,
            width=0.03,
        )


@policy_registry.register
class UnitreeWoGaitPolicy(UnitreePolicy):
    cfg_policy: UnitreeWoGaitPolicyCfg

    def __init__(self, cfg_policy, device):
        super().__init__(cfg_policy=cfg_policy, device=device)

    def reset(self):
        self.timestep: int = 0

        history_obs_dims = self.cfg_policy.history_obs_dims
        default_history = [np.zeros(dim, dtype=np.float32) for dim in history_obs_dims.values()]
        self._init_history(default_history)

    def get_observation(self, env_data, ctrl_data):
        commands = self._get_commands(ctrl_data)

        gravity_orientation = get_gravity_orientation(env_data.base_quat)
        obs_current = [
            env_data.base_ang_vel * self.obs_scales.ang_vel,
            gravity_orientation * self.obs_scales.gravity,
            commands * self.obs_scales.command * self.max_cmd,
            (env_data.dof_pos - self.default_dof_pos) * self.obs_scales.dof_pos,
            env_data.dof_vel * self.obs_scales.dof_vel,
            self.last_action,
        ]
        self.history_buf.append(obs_current)

        history_list = [np.concatenate(items, axis=0) for items in zip(*self.history_buf, strict=True)]
        obs = np.concatenate(history_list, axis=0)

        extras = {
            "commands": commands,
        }
        return obs, extras


@policy_registry.register
class MjLabLocoPolicy(UnitreePolicy):
    """unitree_rl_mjlab locomotion policy (ONNX, observation normalizer baked in).

    obs (98) = [ang_vel, gravity, command, sin/cos(phase), dof_pos - default, dof_vel, last_action];
    pd_target = default + action_scale[i] * action[i]. Everything else comes from the ONNX metadata.
    """

    cfg_policy: MjLabLocoPolicyCfg

    def __init__(self, cfg_policy, device):
        self._session = ort.InferenceSession(cfg_policy.policy_file, providers=["CPUExecutionProvider"])
        meta = self._session.get_modelmeta().custom_metadata_map

        def floats(key):
            return [float(v) for v in meta[key].split(",")]

        dof_cfg = DoFConfig(
            joint_names=meta["joint_names"].split(","),
            default_pos=floats("default_joint_pos"),
            stiffness=floats("joint_stiffness"),
            damping=floats("joint_damping"),
        )
        cfg_policy = cfg_policy.model_copy(update={"obs_dof": dof_cfg, "action_dof": dof_cfg})
        super().__init__(cfg_policy=cfg_policy, device=device)
        self._action_scale = np.array(floats("action_scale"))

    def _get_commands(self, ctrl_data):
        commands = super()._get_commands(ctrl_data) * self.max_cmd
        return np.clip(commands, self.cfg_policy.cmd_min, self.cfg_policy.cmd_max)

    def get_observation(self, env_data, ctrl_data):
        commands = self._get_commands(ctrl_data)

        period = self.cfg_policy.gait_period
        phase = (self.timestep * self.dt % period) / period
        moving = np.hypot(commands[0], commands[1]) + abs(commands[2]) > 0.1
        sin_cos = [np.sin(2 * np.pi * phase), np.cos(2 * np.pi * phase)] if moving else [0.0, 0.0]

        obs = np.concatenate(
            [
                env_data.base_ang_vel,
                get_gravity_orientation(env_data.base_quat),
                commands,
                sin_cos,
                env_data.dof_pos - self.default_dof_pos,
                env_data.dof_vel,
                self.last_action,
            ]
        ).astype(np.float32)
        return obs, {"phase": phase, "commands": commands}

    def get_action(self, obs):
        action = self._session.run(None, {"obs": obs[None]})[0][0]
        self.last_action = action.copy()  # raw action is fed back, as in training
        return action * self._action_scale
