"""
core.py - frame source for SkEye.

TODO: @timacias

References:  https://stackoverflow.com/questions/19882415/closing-pygame-window
"""
import cv2
import pygame
import numpy as np
import os
import json
import random
from collections import deque
from dataclasses import dataclass, field
from dotenv import load_dotenv
from datetime import datetime
from pathlib import Path

from board import BOARD_SIZE, Board
from camera import Camera
from camera_calibration import calibrate, CalibrationMonitor
from color_detect import PRESETS, make_mask, find_objects, draw
from L_detection import brick_mask

from fire_scenario import EXAMPLE_SCENARIO, Scenario, Phase

# Constants
COORDS = np.array([[0,0],[BOARD_SIZE,0],[BOARD_SIZE,BOARD_SIZE],[0,BOARD_SIZE]], dtype=np.float32)
CELL_SIZE = 60
HUD_HEIGHT = 80
REPLAY_DIR = Path("replays")
REPLAY_DELAY_MS = 1500
# RGBs for colors
C_BG = (40, 40, 40)
C_GRID = (80, 80, 80)
C_WALL = (200, 200, 200)
C_EXIT = (0, 220, 100)
C_FF = (220, 60, 60)
C_TRAPPED = (60, 100, 220)
C_HUD_BG = (20, 20, 20)
C_TEXT = (230, 230, 230)
C_WIN = (30, 180, 30)
C_LOSS = (180, 30, 30)

# Scenario-supplied env keys to colors, renderable if present in env
ENV_COLORS = {
    "fire":  (220, 100, 0),
    "smoke": (120, 120, 120),
}


def begin_replay_recording(state):
    REPLAY_DIR.mkdir(parents=True, exist_ok=True)

    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    path = REPLAY_DIR / f"{timestamp}.jsonl"

    seed = random.SystemRandom().randrange(2**63)
    random.seed(seed)

    header = {
        "type": "header",
        "version": 1,
        "scenario": state.scenario.name,
        "seed": seed,
        "turn": 0,
        "firefighter": list(state.firefighter.pos),
        "trapped": list(state.trapped.pos),
    }

    with path.open("w", encoding="utf-8") as replay:
        replay.write(json.dumps(header) + "\n")

    return path


def record_replay_turn(path, state):
    step = {
        "type": "turn",
        "turn": state.turn,
        "firefighter": list(state.firefighter.pos),
        "trapped": list(state.trapped.pos),
    }

    with path.open("a", encoding="utf-8") as replay:
        replay.write(json.dumps(step) + "\n")


"""Returns (header, turns, path) or None if no replay exists"""
def load_latest_replay():
    files = [path for path in REPLAY_DIR.glob("*.jsonl") if path.is_file()]
    if not files:
        return None

    path = max(files, key=lambda candidate: candidate.stat().st_mtime)

    try:
        with path.open("r", encoding="utf-8") as replay:
            records = [
                json.loads(line)
                for line in replay
                if line.strip()
            ]
    except (OSError, json.JSONDecodeError) as error:
        print(f"Could not load {path}: {error}")
        return None

    if not records or records[0].get("type") != "header":
        print(f"{path} is not a supported replay file.")
        return None

    header = records[0]
    turns = [record for record in records[1:]
             if record.get("type") == "turn"]
    return header, turns, path


@dataclass
class TokenState:
    pos: tuple[int, int]
    hp:  int

@dataclass
class GameState:
    scenario: Scenario
    firefighter: TokenState
    trapped: TokenState
    env: dict
    phase: Phase = Phase.SETUP
    turn: int = 0
    ff_found_patient: bool = False

    def neighbors(self, cell):
        col, row = cell
        candidates = [(col-1,row-1),(col,row-1),(col+1,row-1),
                      (col-1,row),(col+1,row),
                      (col-1,row+1),(col,row+1),(col+1,row+1)]
        return [
            nb for nb in candidates
            if 0 <= nb[0] < self.scenario.cols
            and 0 <= nb[1] < self.scenario.rows
            and frozenset([cell, nb]) not in self.scenario.walls
        ]

    def reachable(self, start, max_steps, blocked: set = frozenset()):
        """BFS from start up to max_steps. Returns {cell: steps} for all reachable cells."""
        visited = {start: 0}
        queue   = deque([start])
        while queue:
            cell  = queue.popleft()
            steps = visited[cell]
            if steps >= max_steps:
                continue
            for nb in self.neighbors(cell):
                if nb not in visited and nb not in blocked:
                    visited[nb] = steps + 1
                    queue.append(nb)
        return visited

    def commit_step(self, ff_dest, tp_dest) -> list[str]:
        if self.phase != Phase.ACTIVE:
            return []

        events = []
        self.turn += 1

        # Move firefighter (fire cells are blocked)
        if ff_dest and ff_dest != self.firefighter.pos:
            if ff_dest in self.reachable(self.firefighter.pos, self.scenario.firefighter_moves, blocked=self.env.get("fire", set())):
                self.firefighter.pos = ff_dest
                events.append(f"Firefighter moved to {ff_dest}.")
            else:
                events.append(f"Firefighter move to {ff_dest} is invalid — skipped.")

        # Check escort
        if not self.ff_found_patient:
            if self.firefighter.pos == self.trapped.pos or self.trapped.pos in self.neighbors(self.firefighter.pos):
                self.ff_found_patient = True
                events.append("Firefighter has reached the patient!")

        # Move trapped person (only if escorted, fire cells blocked)
        if tp_dest and tp_dest != self.trapped.pos:
            if not self.ff_found_patient:
                events.append("Patient cannot move — firefighter has not reached them yet.")
            elif tp_dest in self.reachable(self.trapped.pos, self.scenario.trapped_moves, blocked=self.env.get("fire", set())):
                self.trapped.pos = tp_dest
                events.append(f"Patient moved to {tp_dest}.")
            else:
                events.append(f"Patient move to {tp_dest} is invalid — skipped.")
        # Scenario hooks
        events += self.scenario.on_step_end(self)
        result  = self.scenario.check_win_loss(self)
        if result is not None:
            self.phase = result
        return events


def new_game(scenario: Scenario) -> GameState:
    return GameState(
        scenario = scenario,
        firefighter = TokenState(pos=scenario.firefighter_start, hp=scenario.firefighter_hp),
        trapped = TokenState(pos=scenario.trapped_start, hp=scenario.trapped_hp),
        env = scenario.initial_env(),
    )

# TODO: move commonly used functions to a utils file/library
def filter_board_objects(objects, board):
    valid = []

    for obj in objects:
        center = obj["center"]
        board_pt = tuple(board.to_board([center])[0])

        if Board.contains(board_pt):
            valid.append(obj)

    return valid


def detect_both(frame, board: Board, scenario: Scenario):
    hsv = cv2.cvtColor(cv2.GaussianBlur(frame, (11, 11), 0), cv2.COLOR_BGR2HSV)

    not_bricks = cv2.bitwise_not(brick_mask(frame))
    ff_mask = cv2.bitwise_and(make_mask(hsv, PRESETS[scenario.firefighter_color]), not_bricks)
    tp_mask = cv2.bitwise_and(make_mask(hsv, PRESETS[scenario.trapped_color]), not_bricks)
    ff_objects = filter_board_objects(find_objects(ff_mask), board)
    tp_objects = filter_board_objects(find_objects(tp_mask), board)


    draw(frame, ff_objects, scenario.firefighter_color)
    draw(frame, tp_objects, scenario.trapped_color)

    
    def best_pos(objects):
        valid_objects = []

        for obj in objects:
            center = obj["center"]
            board_pt = tuple(board.to_board([center])[0])
            # checks to see if the object is inside the board (fixes bug issue 37)
            if Board.contains(board_pt):
                valid_objects.append((obj["area"], board_pt))
        if not valid_objects:
            return None
        # picks largest object and throws out smaller ones (prevents detection of fingers)
        return max(valid_objects, key=lambda o: o[0])[1]


    return best_pos(ff_objects), best_pos(tp_objects)


def board_to_grid(board_pos, scenario: Scenario):
    bx, by = board_pos
    col = int(bx / BOARD_SIZE * scenario.cols)
    row = int(by / BOARD_SIZE * scenario.rows)
    if not Board.contains((bx, by)):
        return None
    return (max(0, min(scenario.cols - 1, col)),
            max(0, min(scenario.rows - 1, row)))

def draw_grid_overlay(frame, board: Board, scenario: Scenario):
    """Draw the scenario's cell grid onto the camera frame."""
    for c in range(scenario.cols + 1):
        x = c / scenario.cols * BOARD_SIZE
        pts = board.to_camera([(x, 0), (x, BOARD_SIZE)]).astype(np.int32)
        cv2.line(frame, tuple(pts[0]), tuple(pts[1]), (255, 255, 0), 1)
    for r in range(scenario.rows + 1):
        y = r / scenario.rows * BOARD_SIZE
        pts = board.to_camera([(0, y), (BOARD_SIZE, y)]).astype(np.int32)
        cv2.line(frame, tuple(pts[0]), tuple(pts[1]), (255, 255, 0), 1)

C_WARN_BG = (170, 30, 30)
C_NOTICE_BG = (30, 130, 50)
_warn_font = None

def draw_calibration_warning(screen, warnings, notice=None):
    """Small banner at the top of the window: red for failing calibration checks, green for a short confirmation."""
    global _warn_font
    if not warnings and not notice:
        return
    if _warn_font is None:
        _warn_font = pygame.font.SysFont("monospace", 16)
    if warnings:
        text = "! " + warnings[0] + (f"  (+{len(warnings) - 1} more)" if len(warnings) > 1 else "")
        bg = C_WARN_BG
    else:
        text, bg = notice, C_NOTICE_BG
    surf = _warn_font.render(text, True, (255, 255, 255))
    pygame.draw.rect(screen, bg, pygame.Rect(0, 0, screen.get_width(), surf.get_height() + 6))
    screen.blit(surf, (8, 3))


SYNC_MSG = "Board changed: put tokens on their cells"

def tokens_match_state(state, pending_ff, pending_tp, scenario):
    """True when the live camera readings put both tokens on the cells the game already has them in."""
    ff = board_to_grid(pending_ff, scenario) if pending_ff else None
    tp = board_to_grid(pending_tp, scenario) if pending_tp else None
    return ff == state.firefighter.pos and tp == state.trapped.pos

def render(screen, font, big_font, state: GameState, pending_ff, pending_tp, warnings=None, notice=None):
    scenario = state.scenario
    screen.fill(C_BG)

    for col in range(scenario.cols):
        for row in range(scenario.rows):
            cell = (col, row)
            rect = pygame.Rect(col * CELL_SIZE, row * CELL_SIZE, CELL_SIZE, CELL_SIZE)

            # Draw env layers in order (smoke under fire)
            cell_color = C_BG
            for key in ("smoke", "fire"):
                if key in state.env and cell in state.env[key]:
                    cell_color = ENV_COLORS[key]

            if cell == scenario.exit_cell:
                cell_color = C_EXIT

            pygame.draw.rect(screen, cell_color, rect)
            pygame.draw.rect(screen, C_GRID, rect, 1)

    # Walls
    for w in scenario.walls:
        a, b = tuple(w)
        ac, ar = a
        bc, br = b
        if ac == bc:
            top_row = min(ar, br) + 1
            x0 = ac * CELL_SIZE
            y  = top_row * CELL_SIZE
            pygame.draw.line(screen, C_WALL, (x0, y), (x0 + CELL_SIZE, y), 3)
        else:
            left_col = min(ac, bc) + 1
            x  = left_col * CELL_SIZE
            y0 = ar * CELL_SIZE
            pygame.draw.line(screen, C_WALL, (x, y0), (x, y0 + CELL_SIZE), 3)

    # Tokens
    for token, color in ((state.firefighter, C_FF), (state.trapped, C_TRAPPED)):
        col, row = token.pos
        cx = col * CELL_SIZE + CELL_SIZE // 2
        cy = row * CELL_SIZE + CELL_SIZE // 2
        pygame.draw.circle(screen, color, (cx, cy), CELL_SIZE // 3)

    # Pending positions (live CV detections, not yet committed)
    for pending, color, label in (
        (pending_ff, C_FF,      "Firefighter"),
        (pending_tp, C_TRAPPED, "Patient"),
    ):
        if pending is None:
            continue
        col, row  = pending
        cx = col * CELL_SIZE + CELL_SIZE // 2
        cy = row * CELL_SIZE + CELL_SIZE // 2

        # Hollow circle to distinguish from committed position
        pygame.draw.circle(screen, color, (cx, cy), CELL_SIZE // 3, 2)

        # Check validity
        if label == "Firefighter":
            blocked = state.env.get("fire", set())
            valid = pending in state.reachable(state.firefighter.pos, state.scenario.firefighter_moves, blocked)
        else:
            blocked = state.env.get("fire", set())
            valid = state.ff_found_patient and pending in state.reachable(state.trapped.pos, state.scenario.trapped_moves, blocked)

        if not valid:
            warning = font.render("Invalid", True, (255, 60, 60))
            screen.blit(warning, (cx + CELL_SIZE // 2, cy - 10))

    # HUD
    hud_y = scenario.rows * CELL_SIZE
    pygame.draw.rect(screen, C_HUD_BG, pygame.Rect(0, hud_y, scenario.cols * CELL_SIZE, HUD_HEIGHT))
    screen.blit(font.render(f"Firefighter HP : {state.firefighter.hp}  Turn: {state.turn}", True, C_FF),      (20, hud_y + 15))
    screen.blit(font.render(f"Patient HP     : {state.trapped.hp}",                          True, C_TRAPPED), (20, hud_y + 45))

    # Win / loss overlay
    if state.phase in (Phase.WIN, Phase.LOSS):
        overlay = pygame.Surface((scenario.cols * CELL_SIZE, scenario.rows * CELL_SIZE), pygame.SRCALPHA)
        color = C_WIN if state.phase == Phase.WIN else C_LOSS
        overlay.fill((*color, 180))
        screen.blit(overlay, (0, 0))
        label = "Successful Rescue!" if state.phase == Phase.WIN else "Rescue Failed."
        text  = big_font.render(label, True, (255, 255, 255))
        screen.blit(text, text.get_rect(center=(scenario.cols * CELL_SIZE // 2, scenario.rows * CELL_SIZE // 2)))
    draw_calibration_warning(screen, warnings, notice)
    pygame.display.flip()


def render_setup(screen, font, scenario: Scenario, warnings=None, notice=None):
    screen.fill(C_BG)
    for i, line in enumerate(scenario.setup_instructions(scenario)):
        screen.blit(font.render(line, True, C_TEXT), (40, 80 + i * 40))
    draw_calibration_warning(screen, warnings, notice)
    pygame.display.flip()

def main():
    load_dotenv()
    scenario = EXAMPLE_SCENARIO

    pygame.display.init()
    pygame.font.init()
    screen = pygame.display.set_mode((scenario.cols * CELL_SIZE, scenario.rows * CELL_SIZE + HUD_HEIGHT))
    pygame.display.set_caption(f"Fire Evacuation — {scenario.name}")
    font = pygame.font.SysFont("monospace", 20)
    big_font = pygame.font.SysFont("monospace", 36, bold=True)
    clock = pygame.time.Clock()

    state = new_game(scenario)
    board = None
    last_index = -1
    pending_ff = None
    pending_tp = None

    recording_path = None
    replaying = False
    replay_turns = []
    replay_index = 0
    next_replay_at = 0


    with Camera(int(os.environ["CAMERA_DEVICE_NO"])) as cam:
        using_wayland = os.environ["XDG_SESSION_TYPE"] == "wayland"

        corners = calibrate(cam)
        if corners is None:
            raise SystemExit("Calibration failed.")
        board = Board(corners)
        monitor = CalibrationMonitor()
        warnings = []
        notice, notice_until = None, 0
        needs_sync = False

        print("Board locked. SPACE to start, N to commit a step, S to toggle recording, X to replay the latest recording, R to restart the scenario, and Q to quit.")
        try:
            running = True
            while running:
                key = cv2.waitKey(1) & 0xFF
                if key == ord("q"):
                    running = False
                    break

                f = cam.read()
                if not using_wayland and cv2.getWindowProperty("camera", cv2.WND_PROP_VISIBLE) < 1:
                    running = False
                    break

                if f is not None and f.index != last_index:
                    last_index = f.index
                    frame = f.image.copy()
                    warnings = monitor.update(f.image)
                    if monitor.corners is not None:
                        board = Board(monitor.corners)
                    pending_ff, pending_tp = detect_both(frame, board, scenario)
                    if needs_sync and tokens_match_state(state, pending_ff, pending_tp, scenario):
                        needs_sync = False
                    cv2.polylines(frame, [board.corners_px.astype(np.int32)], True, (0, 255, 0), 2)
                    draw_grid_overlay(frame, board, scenario)
                    for i, msg in enumerate(([SYNC_MSG] if needs_sync else []) + warnings):
                        cv2.putText(frame, msg, (10, 25 + 22 * i),
                                    cv2.FONT_HERSHEY_SIMPLEX, 0.55, (0, 0, 255), 1, cv2.LINE_AA)
                    cv2.imshow("camera", frame)

                # Pygame events
                for event in pygame.event.get():
                    if event.type == pygame.QUIT:
                        running = False
                        break
                    elif event.type == pygame.KEYDOWN:
                        if event.key == pygame.K_SPACE and state.phase == Phase.SETUP:
                            state.phase = Phase.ACTIVE
                            print("Game started.")
                        elif event.key == pygame.K_s and not replaying:
                            if recording_path is not None:
                                print(f"Recording saved to {recording_path}")
                                recording_path = None
                            elif state.turn != 0 or state.phase not in (Phase.SETUP, Phase.ACTIVE):
                                print("Start recording before the first turn.")
                            else:
                                recording_path = begin_replay_recording(state)
                                print(f"Recording to {recording_path}")
                        elif event.key == pygame.K_x:
                            loaded = load_latest_replay()
                            if loaded is None:
                                print("No valid replay was found.")
                            else:
                                header, replay_turns, replay_path = loaded

                                if header.get("scenario") != scenario.name:
                                    print("Replay scenario does not match: "
                                          f"{header.get('scenario')!r}")
                                else:
                                    state = new_game(scenario)
                                    state.phase = Phase.ACTIVE
                                    random.seed(int(header["seed"]))

                                    recording_path = None
                                    replay_index = 0
                                    replaying = True
                                    next_replay_at = pygame.time.get_ticks()
                                    needs_sync = False
                                    print(f"Playing {replay_path} ({len(replay_turns)} turns).")

                        elif (event.key == pygame.K_n and state.phase == Phase.ACTIVE and not needs_sync and not replaying):
                            ff_grid = board_to_grid(pending_ff, scenario) if pending_ff else None
                            tp_grid = board_to_grid(pending_tp, scenario) if pending_tp else None
                            for e in state.commit_step(ff_grid, tp_grid):
                                print(e)
                            if recording_path is not None:
                                record_replay_turn(recording_path, state)
                        elif event.key == pygame.K_r:
                            state = new_game(scenario)
                            recording_path = None
                            replaying = False
                            needs_sync = True

                # advance automatic replay
                now = pygame.time.get_ticks()
                if replaying and now >= next_replay_at:
                    if replay_index >= len(replay_turns):
                        replaying = False
                        print("Replay finished.")
                    else:
                        step = replay_turns[replay_index]
                        ff_dest = tuple(step["firefighter"])
                        tp_dest = tuple(step["trapped"])

                        for message in state.commit_step(ff_dest, tp_dest):
                            print(f"[Replay] {message}")

                        replay_index += 1
                        next_replay_at = now + REPLAY_DELAY_MS

                live_notice = notice if pygame.time.get_ticks() < notice_until else None
                shown = ([SYNC_MSG] if needs_sync else []) + warnings
                if state.phase == Phase.SETUP:
                    render_setup(screen, font, scenario, shown, live_notice)
                else:
                    if replaying:
                        # Do not draw live camera detections over replay state.
                        ff_grid_pending = None
                        tp_grid_pending = None
                    else:
                        ff_grid_pending = (
                            board_to_grid(pending_ff, scenario)
                            if pending_ff else None
                        )
                        tp_grid_pending = (
                            board_to_grid(pending_tp, scenario)
                            if pending_tp else None
                        )
                    render(screen, font, big_font, state, ff_grid_pending, tp_grid_pending, shown, live_notice)
                clock.tick(30)
        except KeyboardInterrupt:
            print("Program recieved SIGINT")

        finally:
            print("[Core] Entering cleanup...")
            cv2.destroyAllWindows()
            cv2.waitKey(1)
            pygame.quit()
            pygame.display.quit()
            print("[Core] GUI closed, releasing camera...")

if __name__ == "__main__":
    main()
