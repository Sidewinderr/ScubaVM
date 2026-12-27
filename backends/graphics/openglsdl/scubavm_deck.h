// SPDX-License-Identifier: GPL-2.0-or-later
// ScubaVM: crash-proof 640x480 companion touch deck (Trackpad, Keyboard, Actions, Swap).
// Matches ScubaSaturn's ocean-navy / cyan / banana-gold sibling palette with Inter TTF.
// Renders into a CPU RGBA8888 buffer ONLY when state changes, uploads to a single
// GLES2 texture, and blits onto the companion 640x480 panel via an isolated shader.
#pragma once

#include <GLES2/gl2.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <algorithm>
#include <string>
#include <vector>
#include "scuba_font.h"

extern "C" {
extern int g_scubavm_panel_x;
extern int g_scubavm_panel_w;
extern int g_scubavm_panel_h;
extern int g_scubavm_cur_x;
extern int g_scubavm_cur_y;
extern int g_scubavm_ffwd;
}

namespace scubavm {

enum DeckPage {
	PAGE_TRACKPAD = 0,
	PAGE_KEYBOARD = 1,
	PAGE_ACTIONS  = 2,
	PAGE_NOTES    = 3,
};

struct DeckAction {
	enum Kind {
		NONE = 0,
		MOUSE_REL,
		MOUSE_BTN,     // btn: 1=left, 2=right, down: true/false
		KEY_CODE,      // ascii or special keycode
		TEXT_WORD,     // e.g. "look\n", "take\n"
		SWAP_LAYOUT,
		ACTION_QUIT,
		ACTION_MENU,
		ACTION_PAUSE,
		ACTION_SKIP_LINE,
		ACTION_SKIP_CUTSCENE,
		ACTION_QUICKSAVE,
		ACTION_INVENTORY,
		ACTION_FFWD,
		ACTION_SCREENSHOT,
	};
	Kind kind = NONE;
	int dx = 0, dy = 0;
	int btn = 0;
	bool down = false;
	int key = 0;
	bool shift = false, ctrl = false, alt = false;
	std::string text;
};

struct DeckButton {
	int x, y, w, h;
	const char *label;
	int key; // ASCII or special negative code
	bool contains(int px, int py) const {
		return px >= x && px < x + w && py >= y && py < y + h;
	}
};

enum SpecialKey {
	SK_SHIFT = -1,
	SK_CTRL  = -2,
	SK_ALT   = -3,
	SK_BKSP  = -4,
	SK_ENTER = -5,
	SK_ESC   = -6,
	SK_F1    = -7,
	SK_F5    = -8,
	SK_SPACE = 32,
	SK_WORD_LOOK = -20,
	SK_WORD_TAKE = -21,
	SK_WORD_OPEN = -22,
	SK_WORD_USE  = -23,
	SK_WORD_TALK = -24,
};

class Deck {
public:
	static constexpr int W = 640;
	static constexpr int H = 480;

	DeckPage page = PAGE_TRACKPAD;
	bool light_theme = false;
	uint32_t accent_ = 0;		// from run.py (BananaOS's accent), 0 = the theme's own
	uint32_t accent_ink_ = 0;
	bool shift_on = false;
	bool ctrl_on = false;
	bool alt_on = false;
	bool lbtn_down = false;
	bool rbtn_down = false;
	int pressed_id = -1;
	float sensitivity = 1.6f;

	std::string clock_str = "--:--";
	int battery_pct = -1;
	bool charging = false;
	double last_sys_poll = -10.0;
	double start_time_ = -1.0;
	double last_touch_time_ = -1.0;
	bool dimmed_ = false;

	// M6 Notes / Notepad state
	bool notes_text_mode_ = false;
	int note_scroll_ = 0;
	std::vector<std::string> note_lines_;
	bool notes_loaded_ = false;
	std::vector<uint8_t> sketch_;
	int sketch_last_x_ = -1, sketch_last_y_ = -1;
	static constexpr int SKETCH_Y0 = 112;
	static constexpr int SKETCH_Y1 = 468;
	static constexpr int SKETCH_H  = SKETCH_Y1 - SKETCH_Y0;
	static constexpr double IDLE_DIM_SEC = 60.0;

	static double now_sec() {
		struct timespec ts;
		clock_gettime(CLOCK_MONOTONIC, &ts);
		return ts.tv_sec + ts.tv_nsec * 1e-9;
	}

	void mark_dirty() { dirty_ = true; }

	static uint32_t env_color(const char *name) {
		const char *env = getenv(name);
		unsigned int rgb = 0;
		if (!env || strlen(env) != 6 || sscanf(env, "%6x", &rgb) != 1) return 0;
		return scuba::RGBA(rgb >> 16, (rgb >> 8) & 0xFF, rgb & 0xFF);
	}

	scuba::ThemeColors palette() const {
		scuba::ThemeColors t = base_palette();
		if (accent_ && accent_ink_) {
			t.accent = accent_;
			t.accentInk = accent_ink_;
		}
		return t;
	}

	scuba::ThemeColors base_palette() const {
		if (light_theme) {
			return {
				scuba::RGBA(236, 233, 224), scuba::RGBA(255, 253, 248), scuba::RGBA(244, 240, 232),
				scuba::RGBA(196, 192, 182), scuba::RGBA(20, 26, 36),    scuba::RGBA(98, 106, 118),
				scuba::RGBA(214, 144, 0),   scuba::RGBA(255, 255, 255), scuba::RGBA(202, 58, 58),
				scuba::RGBA(42, 148, 86),   scuba::RGBA(14, 138, 196),
			};
		}
		// ScubaSaturn sibling palette: ocean navy + Saturn ring cyan + banana gold
		return {
			scuba::RGBA(11, 22, 34),    scuba::RGBA(19, 34, 52),    scuba::RGBA(26, 46, 70),
			scuba::RGBA(38, 66, 94),    scuba::RGBA(244, 246, 248), scuba::RGBA(142, 162, 184),
			scuba::RGBA(245, 184, 40),  scuba::RGBA(14, 22, 32),    scuba::RGBA(238, 82, 85),
			scuba::RGBA(76, 194, 120),  scuba::RGBA(56, 189, 248),
		};
	}

	void poll_system(double now) {
		if (now - last_sys_poll < 5.0) return;
		last_sys_poll = now;
		time_t t = time(nullptr);
		struct tm lt{};
		localtime_r(&t, &lt);
		char cb[16];
		strftime(cb, sizeof(cb), "%H:%M", &lt);
		if (clock_str != cb) { clock_str = cb; dirty_ = true; }

		int nb = -1; bool chg = false;
		const char *bats[] = { "battery", "rk817-battery", "rk818-battery", "BAT0" };
		for (const char *b : bats) {
			char cp[128], sp[128];
			snprintf(cp, sizeof(cp), "/sys/class/power_supply/%s/capacity", b);
			FILE *f = fopen(cp, "r");
			if (!f) continue;
			int pct = -1;
			if (fscanf(f, "%d", &pct) == 1 && pct >= 0 && pct <= 100) nb = pct;
			fclose(f);
			snprintf(sp, sizeof(sp), "/sys/class/power_supply/%s/status", b);
			f = fopen(sp, "r");
			if (f) {
				char st[64] = {};
				if (fgets(st, sizeof(st), f)) chg = (strncmp(st, "Charging", 8) == 0);
				fclose(f);
			}
			if (nb >= 0) break;
		}
		if (nb != battery_pct || chg != charging) { battery_pct = nb; charging = chg; dirty_ = true; }
	}

	// Handle touch in companion panel local coordinates (0..640, 0..480)
	std::vector<DeckAction> on_touch(int finger_id, int type, int px, int py) {
		// type: 0 = down, 1 = motion, 2 = up
		std::vector<DeckAction> out;
		double now = now_sec();
		last_touch_time_ = now;
		if (dimmed_) {
			dimmed_ = false;
			dirty_ = true;
			if (type == 0) return out; // swallow wake tap
		}

		// Top tab bar (y: 6..58) — 5 spacious tabs (120px wide each)
		if (type == 0 && py >= 6 && py < 58) {
			int bw = 120;
			int tab = (px - 10) / (bw + 5);
			if (tab == 0) { page = PAGE_TRACKPAD; dirty_ = true; return out; }
			if (tab == 1) { page = PAGE_KEYBOARD; dirty_ = true; return out; }
			if (tab == 2) { page = PAGE_ACTIONS;  dirty_ = true; return out; }
			if (tab == 3) { page = PAGE_NOTES;    dirty_ = true; return out; }
			if (tab == 4) {
				DeckAction a; a.kind = DeckAction::SWAP_LAYOUT; out.push_back(a);
				dirty_ = true;
				return out;
			}
		}

		if (page == PAGE_TRACKPAD) {
			handle_trackpad(finger_id, type, px, py, now, out);
		} else if (page == PAGE_KEYBOARD) {
			handle_keyboard(type, px, py, out);
		} else if (page == PAGE_NOTES) {
			handle_notes(type, px, py);
		} else {
			handle_actions(type, px, py, out);
		}
		return out;
	}

	void draw_gl(int win_w, int win_h, int panel_x) {
		static bool s_theme_init = false;
		if (!s_theme_init) {
			s_theme_init = true;
			const char *env = getenv("SCUBAVM_THEME");
			if (env && strcmp(env, "light") == 0) light_theme = true;
			else if (env && strcmp(env, "dark") == 0) light_theme = false;
			else light_theme = scuba::DetectLightTheme();
			accent_ = env_color("SCUBAVM_ACCENT");
			accent_ink_ = env_color("SCUBAVM_ACCENT_INK");
			dirty_ = true;
		}
		double now = now_sec();
		if (start_time_ < 0.0) start_time_ = now;
		if (last_touch_time_ < 0.0) last_touch_time_ = now;
		poll_system(now);
		bool want_dim = (now - last_touch_time_) > IDLE_DIM_SEC;
		if (want_dim != dimmed_) { dimmed_ = want_dim; dirty_ = true; }

		if (pixels_.empty()) { pixels_.assign(W * H, 0); dirty_ = true; }
		if (!init_gl()) return;

		if (dirty_) {
			render_cpu();
			dirty_ = false;
			glActiveTexture(GL_TEXTURE0);
			glBindTexture(GL_TEXTURE_2D, tex_);
			glPixelStorei(GL_UNPACK_ALIGNMENT, 4);
			glTexSubImage2D(GL_TEXTURE_2D, 0, 0, 0, W, H, GL_RGBA, GL_UNSIGNED_BYTE, pixels_.data());
		}

		GLint prev_fbo = 0, prev_vp[4] = {0, 0, win_w, win_h};
		GLint prev_prog = 0, prev_tex = 0, prev_buf = 0;
		GLboolean prev_scissor = glIsEnabled(GL_SCISSOR_TEST);
		GLboolean prev_depth   = glIsEnabled(GL_DEPTH_TEST);
		GLboolean prev_blend   = glIsEnabled(GL_BLEND);
		glGetIntegerv(GL_FRAMEBUFFER_BINDING, &prev_fbo);
		glGetIntegerv(GL_VIEWPORT, prev_vp);
		glGetIntegerv(GL_CURRENT_PROGRAM, &prev_prog);
		glGetIntegerv(GL_TEXTURE_BINDING_2D, &prev_tex);
		glGetIntegerv(GL_ARRAY_BUFFER_BINDING, &prev_buf);

		// Scale deck texture cleanly to real panel size (640x480 on RG DS, 1024x768 on RG DS Plus)
		int pw = (g_scubavm_panel_w > 0) ? g_scubavm_panel_w : W;
		int ph = (g_scubavm_panel_h > 0) ? g_scubavm_panel_h : H;
		glBindFramebuffer(GL_FRAMEBUFFER, 0);
		glViewport(panel_x, 0, pw, ph);
		glEnable(GL_SCISSOR_TEST);
		glScissor(panel_x, 0, pw, ph);
		glDisable(GL_DEPTH_TEST);
		glDisable(GL_STENCIL_TEST);
		glDisable(GL_BLEND);
		glDisable(GL_CULL_FACE);

		glUseProgram(prog_);
		glActiveTexture(GL_TEXTURE0);
		glBindTexture(GL_TEXTURE_2D, tex_);
		glUniform1i(u_tex_, 0);
		glBindBuffer(GL_ARRAY_BUFFER, 0);

		static const float kQuad[8] = { -1,-1,  1,-1,  -1,1,  1,1 };
		static const float kUv[8]   = {  0, 1,  1, 1,   0,0,  1,0 };
		glEnableVertexAttribArray(a_pos_);
		glEnableVertexAttribArray(a_uv_);
		glVertexAttribPointer(a_pos_, 2, GL_FLOAT, GL_FALSE, 0, kQuad);
		glVertexAttribPointer(a_uv_,  2, GL_FLOAT, GL_FALSE, 0, kUv);
		glDrawArrays(GL_TRIANGLE_STRIP, 0, 4);
		glDisableVertexAttribArray(a_pos_);
		glDisableVertexAttribArray(a_uv_);

		// Restore GL state cleanly for ScummVM OpenGL renderer
		glBindBuffer(GL_ARRAY_BUFFER, (GLuint)prev_buf);
		glBindTexture(GL_TEXTURE_2D, (GLuint)prev_tex);
		glUseProgram((GLuint)prev_prog);
		if (!prev_scissor) glDisable(GL_SCISSOR_TEST);
		if (prev_depth) glEnable(GL_DEPTH_TEST);
		if (prev_blend) glEnable(GL_BLEND);
		glViewport(prev_vp[0], prev_vp[1], prev_vp[2], prev_vp[3]);
		glBindFramebuffer(GL_FRAMEBUFFER, (GLuint)prev_fbo);
	}

private:
	std::vector<uint32_t> pixels_;
	bool dirty_ = true;
	GLuint prog_ = 0, tex_ = 0;
	GLint a_pos_ = -1, a_uv_ = -1, u_tex_ = -1;
	bool gl_ok_ = false, gl_tried_ = false;

	// Trackpad gesture state
	int tp_fid_ = -1;
	int tp_last_x_ = 0, tp_last_y_ = 0;
	int tp_start_x_ = 0, tp_start_y_ = 0;
	double tp_down_time_ = 0.0;
	bool tp_moved_ = false;
	int active_fingers_ = 0;

	bool init_gl() {
		if (gl_ok_ && prog_ && tex_ && glIsProgram(prog_) && glIsTexture(tex_)) return true;
		if (gl_ok_) {
			// GL context was recreated by ScummVM; rebuild deck shader & texture.
			prog_ = 0; tex_ = 0;
			gl_ok_ = false; gl_tried_ = false;
			dirty_ = true;
		}
		if (gl_tried_) return false;
		gl_tried_ = true;
		static const char *vs_src =
			"attribute vec2 aPos; attribute vec2 aUv; varying vec2 vUv;\n"
			"void main() { vUv = aUv; gl_Position = vec4(aPos, 0.0, 1.0); }\n";
		static const char *fs_src =
			"precision mediump float; uniform sampler2D uTex; varying vec2 vUv;\n"
			"void main() { gl_FragColor = texture2D(uTex, vUv); }\n";
		GLuint vs = glCreateShader(GL_VERTEX_SHADER);
		glShaderSource(vs, 1, &vs_src, nullptr); glCompileShader(vs);
		GLuint fs = glCreateShader(GL_FRAGMENT_SHADER);
		glShaderSource(fs, 1, &fs_src, nullptr); glCompileShader(fs);
		prog_ = glCreateProgram();
		glAttachShader(prog_, vs); glAttachShader(prog_, fs); glLinkProgram(prog_);
		glDeleteShader(vs); glDeleteShader(fs);
		GLint ok = 0; glGetProgramiv(prog_, GL_LINK_STATUS, &ok);
		if (!ok) return false;
		a_pos_ = glGetAttribLocation(prog_, "aPos");
		a_uv_  = glGetAttribLocation(prog_, "aUv");
		u_tex_ = glGetUniformLocation(prog_, "uTex");
		glGenTextures(1, &tex_);
		glBindTexture(GL_TEXTURE_2D, tex_);
		glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MIN_FILTER, GL_LINEAR);
		glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MAG_FILTER, GL_LINEAR);
		glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_WRAP_S, GL_CLAMP_TO_EDGE);
		glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_WRAP_T, GL_CLAMP_TO_EDGE);
		glTexImage2D(GL_TEXTURE_2D, 0, GL_RGBA, W, H, 0, GL_RGBA, GL_UNSIGNED_BYTE, pixels_.data());
		gl_ok_ = true;
		return true;
	}

	void handle_trackpad(int fid, int type, int px, int py, double now, std::vector<DeckAction> &out) {
		// Huge thumb click buttons at bottom (y: 374..468)
		if (py >= 374 && py <= 468 && type != 1) {
			bool is_left = (px < 320);
			bool down = (type == 0);
			if (is_left) {
				lbtn_down = down;
				DeckAction a; a.kind = DeckAction::MOUSE_BTN; a.btn = 1; a.down = down;
				out.push_back(a);
			} else {
				rbtn_down = down;
				DeckAction a; a.kind = DeckAction::MOUSE_BTN; a.btn = 2; a.down = down;
				out.push_back(a);
			}
			dirty_ = true;
			return;
		}
		// Relative trackpad zone (y: 66..362)
		if (type == 0 && py >= 66 && py < 366) {
			active_fingers_++;
			if (tp_fid_ < 0) {
				tp_fid_ = fid;
				tp_start_x_ = tp_last_x_ = px;
				tp_start_y_ = tp_last_y_ = py;
				tp_down_time_ = now;
				tp_moved_ = false;
			}
		} else if (type == 1 && fid == tp_fid_) {
			int dx = (int)roundf((px - tp_last_x_) * sensitivity);
			int dy = (int)roundf((py - tp_last_y_) * sensitivity);
			if (abs(px - tp_start_x_) > 8 || abs(py - tp_start_y_) > 8) tp_moved_ = true;
			tp_last_x_ = px;
			tp_last_y_ = py;
			if (dx != 0 || dy != 0) {
				DeckAction a; a.kind = DeckAction::MOUSE_REL; a.dx = dx; a.dy = dy;
				out.push_back(a);
			}
		} else if (type == 2) {
			bool two_finger = (active_fingers_ >= 2);
			active_fingers_ = 0;
			if (fid == tp_fid_) {
				if (!tp_moved_ && (now - tp_down_time_) < 0.35) {
					int b = two_finger ? 2 : 1;
					DeckAction d; d.kind = DeckAction::MOUSE_BTN; d.btn = b; d.down = true;
					DeckAction u; u.kind = DeckAction::MOUSE_BTN; u.btn = b; u.down = false;
					out.push_back(d); out.push_back(u);
				}
				tp_fid_ = -1;
			}
		}
	}

	std::vector<DeckButton> build_kb_buttons() const {
		std::vector<DeckButton> bs;
		auto add_row = [&](int y, int h, const char *chars) {
			int n = (int)strlen(chars);
			int gap = 4, pad = 8;
			int kw = (W - pad * 2 - gap * (n - 1)) / n;
			for (int i = 0; i < n; ++i) {
				bs.push_back({ pad + i * (kw + gap), y, kw, h, nullptr, (int)(unsigned char)chars[i] });
			}
		};
		// Quick word / verb shortcuts row (y: 66, h: 44)
		bs.push_back({   8, 66, 86, 44, "LOOK", SK_WORD_LOOK });
		bs.push_back({  98, 66, 86, 44, "TAKE", SK_WORD_TAKE });
		bs.push_back({ 188, 66, 86, 44, "OPEN", SK_WORD_OPEN });
		bs.push_back({ 278, 66, 86, 44, "USE",  SK_WORD_USE });
		bs.push_back({ 368, 66, 86, 44, "TALK", SK_WORD_TALK });
		bs.push_back({ 458, 66, 84, 44, "F1",   SK_F1 });
		bs.push_back({ 546, 66, 86, 44, "F5",   SK_F5 });

		// Number + QWERTY rows (>= 56px tall!)
		add_row(120, 56, "1234567890-");
		add_row(182, 58, "QWERTYUIOP");
		add_row(246, 58, "ASDFGHJKL");
		add_row(310, 58, "ZXCVBNM.,");

		// Bottom modifier / control row (y: 378, h: 88)
		bs.push_back({   8, 378,  84, 88, "SHIFT", SK_SHIFT });
		bs.push_back({  96, 378,  72, 88, "CTRL",  SK_CTRL });
		bs.push_back({ 172, 378, 166, 88, "SPACE", SK_SPACE });
		bs.push_back({ 342, 378,  92, 88, "BKSP",  SK_BKSP });
		bs.push_back({ 438, 378,  90, 88, "ESC",   SK_ESC });
		bs.push_back({ 532, 378, 100, 88, "ENTER", SK_ENTER });
		return bs;
	}

	void handle_keyboard(int type, int px, int py, std::vector<DeckAction> &out) {
		if (type != 0) return;
		auto bs = build_kb_buttons();
		for (const auto &b : bs) {
			if (!b.contains(px, py)) continue;
			if (b.key == SK_SHIFT) { shift_on = !shift_on; dirty_ = true; return; }
			if (b.key == SK_CTRL)  { ctrl_on = !ctrl_on;   dirty_ = true; return; }
			if (b.key == SK_ALT)   { alt_on = !alt_on;     dirty_ = true; return; }
			if (b.key <= SK_WORD_LOOK) {
				DeckAction a; a.kind = DeckAction::TEXT_WORD;
				if (b.key == SK_WORD_LOOK) a.text = "look\n";
				else if (b.key == SK_WORD_TAKE) a.text = "take\n";
				else if (b.key == SK_WORD_OPEN) a.text = "open\n";
				else if (b.key == SK_WORD_USE)  a.text = "use\n";
				else if (b.key == SK_WORD_TALK) a.text = "talk\n";
				out.push_back(a);
				return;
			}
			DeckAction a; a.kind = DeckAction::KEY_CODE;
			a.key = b.key; a.shift = shift_on; a.ctrl = ctrl_on; a.alt = alt_on;
			out.push_back(a);
			shift_on = false; ctrl_on = false; alt_on = false;
			dirty_ = true;
			return;
		}
	}

	void handle_actions(int type, int px, int py, std::vector<DeckAction> &out) {
		if (type != 0) return;
		struct ActBtn { int x, y, w, h; DeckAction::Kind k; };
		static const ActBtn kBtns[] = {
			{  14,  84, 298, 76, DeckAction::ACTION_MENU },
			{ 328,  84, 298, 76, DeckAction::ACTION_QUICKSAVE },
			{  14, 174, 298, 76, DeckAction::ACTION_SKIP_LINE },
			{ 328, 174, 298, 76, DeckAction::ACTION_SKIP_CUTSCENE },
			{  14, 264, 298, 76, DeckAction::ACTION_PAUSE },
			{ 328, 264, 298, 76, DeckAction::ACTION_INVENTORY },
			{  14, 366, 194, 86, DeckAction::ACTION_FFWD },
			{ 222, 366, 196, 86, DeckAction::ACTION_SCREENSHOT },
			{ 432, 366, 194, 86, DeckAction::ACTION_QUIT },
		};
		for (const auto &b : kBtns) {
			if (px >= b.x && px < b.x + b.w && py >= b.y && py < b.y + b.h) {
				if (b.k == DeckAction::ACTION_FFWD) {
					g_scubavm_ffwd = (g_scubavm_ffwd + 1) % 3;
					dirty_ = true;
					return;
				}
				DeckAction a; a.kind = b.k;
				out.push_back(a);
				return;
			}
		}
	}

	void load_notes_once() {
		if (notes_loaded_) return;
		notes_loaded_ = true;
		note_lines_.clear();
		const char *root_env = getenv("SCUBAVM_ROOT");
		std::string base = std::string((root_env && root_env[0]) ? root_env : "/data/banana/scubavm") + "/userdata/notes";
		const char *gname = getenv("SCUBAVM_GAME_NAME");
		std::vector<std::string> cands;
		if (gname && gname[0]) {
			cands.push_back(base + "/" + gname + ".txt");
		}
		cands.push_back(base + "/notes.txt");
		for (const auto &p : cands) {
			FILE *f = fopen(p.c_str(), "r");
			if (!f) continue;
			char buf[256];
			while (fgets(buf, sizeof(buf), f)) {
				size_t n = strlen(buf);
				while (n > 0 && (buf[n - 1] == '\n' || buf[n - 1] == '\r')) buf[--n] = 0;
				note_lines_.push_back(buf);
			}
			fclose(f);
			return;
		}
	}

	void sketch_dot(int sx, int sy) {
		for (int dy = -2; dy <= 2; ++dy) {
			for (int dx = -2; dx <= 2; ++dx) {
				int x = sx + dx, y = sy + dy;
				if (x >= 0 && x < W && y >= 0 && y < SKETCH_H) sketch_[y * W + x] = 1;
			}
		}
	}

	void handle_notes(int type, int px, int py) {
		if (sketch_.empty()) sketch_.assign(W * SKETCH_H, 0);
		if (type == 0 && py >= 64 && py < 106) {
			if (px < 210) { notes_text_mode_ = false; dirty_ = true; return; }
			if (px < 420) { notes_text_mode_ = true; load_notes_once(); dirty_ = true; return; }
			if (!notes_text_mode_) {
				std::fill(sketch_.begin(), sketch_.end(), 0);
				dirty_ = true;
			} else {
				note_scroll_ = (px < 530) ? std::max(0, note_scroll_ - 12) : note_scroll_ + 12;
				dirty_ = true;
			}
			return;
		}
		if (notes_text_mode_) return;
		if (type == 2) { sketch_last_x_ = sketch_last_y_ = -1; return; }
		if (py < SKETCH_Y0 || py >= SKETCH_Y1) return;
		int sy = py - SKETCH_Y0;
		if (type == 0 || sketch_last_x_ < 0) {
			sketch_dot(px, sy);
		} else {
			int dx = px - sketch_last_x_, dy = sy - sketch_last_y_;
			int steps = std::max(abs(dx), abs(dy));
			if (steps < 1) steps = 1;
			for (int i = 0; i <= steps; ++i) {
				sketch_dot(sketch_last_x_ + dx * i / steps, sketch_last_y_ + dy * i / steps);
			}
		}
		sketch_last_x_ = px;
		sketch_last_y_ = sy;
		dirty_ = true;
	}

	void render_cpu() {
		auto t = palette();
		auto &f = scuba::TtfFont::instance();
		if (dimmed_) {
			std::fill(pixels_.begin(), pixels_.end(), scuba::RGBA(4, 6, 10));
			f.draw_centered(pixels_.data(), W, H, 320, 230, "Screen dimmed - tap to wake", 16, scuba::RGBA(48, 60, 74));
			return;
		}
		std::fill(pixels_.begin(), pixels_.end(), t.bg);

		// Top tab bar (5 large tabs, 50px tall)
		const char *tabs[5] = { "PAD", "KEYS", "ACT", "NOTE", "SWAP" };
		int bw = 120;
		for (int i = 0; i < 5; ++i) {
			int bx = 10 + i * (bw + 5);
			bool active = (i < 4 && (int)page == i);
			scuba::DrawCard(pixels_.data(), W, H, bx, 6, bw, 50, 10, active ? t.accent : t.border, active ? t.accent : t.card, 2);
			f.draw_centered(pixels_.data(), W, H, bx + bw / 2, 31, tabs[i], 16, active ? t.accentInk : (i == 4 ? t.badgeBg : t.ink));
		}

		if (page == PAGE_TRACKPAD) {
			// Large relative trackpad pad
			scuba::DrawCard(pixels_.data(), W, H, 12, 68, 616, 292, 14, t.border, t.card, 2);
			f.draw_centered(pixels_.data(), W, H, 320, 198, "TRACKPAD", 24, t.dim);
			f.draw_centered(pixels_.data(), W, H, 320, 232, "1-finger move  |  Tap = Left Click  |  2-finger tap = Right Click", 14, t.dim);
			if (battery_pct >= 0 && battery_pct <= 15 && !charging) {
				scuba::DrawCard(pixels_.data(), W, H, 150, 78, 340, 32, 8, t.warn, t.warn, 1);
				char wb[48];
				snprintf(wb, sizeof(wb), "LOW BATTERY %d%% - SAVE NOW", battery_pct);
				f.draw_centered(pixels_.data(), W, H, 320, 94, wb, 14, scuba::RGBA(255, 255, 255));
			}
			int sess = (start_time_ > 0.0) ? (int)(now_sec() - start_time_) : 0;
			char info[120];
			if (battery_pct >= 0) snprintf(info, sizeof(info), "%s  |  %d%%%s  |  %02d:%02d  |  Cursor %d, %d", clock_str.c_str(), battery_pct, charging ? "+" : "", sess / 60, sess % 60, g_scubavm_cur_x, g_scubavm_cur_y);
			else snprintf(info, sizeof(info), "%s  |  %02d:%02d  |  Cursor %d, %d", clock_str.c_str(), sess / 60, sess % 60, g_scubavm_cur_x, g_scubavm_cur_y);
			f.draw_centered(pixels_.data(), W, H, 320, 336, info, 13, t.badgeBg);

			// Huge Left / Right click thumb buttons
			scuba::DrawCard(pixels_.data(), W, H, 12, 374, 300, 94, 12, lbtn_down ? t.accent : t.border, lbtn_down ? t.accent : t.card, 2);
			f.draw_centered(pixels_.data(), W, H, 162, 421, "LEFT CLICK", 20, lbtn_down ? t.accentInk : t.ink);

			scuba::DrawCard(pixels_.data(), W, H, 328, 374, 300, 94, 12, rbtn_down ? t.accent : t.border, rbtn_down ? t.accent : t.card, 2);
			f.draw_centered(pixels_.data(), W, H, 478, 421, "RIGHT CLICK", 20, rbtn_down ? t.accentInk : t.ink);
		} else if (page == PAGE_NOTES) {
			if (sketch_.empty()) sketch_.assign(W * SKETCH_H, 0);
			scuba::DrawCard(pixels_.data(), W, H, 12, 64, 194, 40, 8, !notes_text_mode_ ? t.accent : t.border, !notes_text_mode_ ? t.accent : t.card, 1);
			f.draw_centered(pixels_.data(), W, H, 109, 84, "NOTEPAD (DRAW)", 14, !notes_text_mode_ ? t.accentInk : t.ink);
			scuba::DrawCard(pixels_.data(), W, H, 214, 64, 198, 40, 8, notes_text_mode_ ? t.accent : t.border, notes_text_mode_ ? t.accent : t.card, 1);
			f.draw_centered(pixels_.data(), W, H, 313, 84, "WALKTHROUGH", 14, notes_text_mode_ ? t.accentInk : t.ink);
			if (!notes_text_mode_) {
				scuba::DrawCard(pixels_.data(), W, H, 420, 64, 208, 40, 8, t.border, t.cardAlt, 1);
				f.draw_centered(pixels_.data(), W, H, 524, 84, "CLEAR PAD", 14, t.ink);
				scuba::DrawCard(pixels_.data(), W, H, 12, SKETCH_Y0, 616, SKETCH_H, 10, t.border, t.card, 2);
				for (int y = 2; y < SKETCH_H - 2; ++y) {
					const uint8_t *src = &sketch_[y * W];
					uint32_t *dst = &pixels_[(SKETCH_Y0 + y) * W];
					for (int x = 14; x < W - 14; ++x) {
						if (src[x]) dst[x] = t.ink;
					}
				}
			} else {
				scuba::DrawCard(pixels_.data(), W, H, 420, 64, 100, 40, 8, t.border, t.cardAlt, 1);
				f.draw_centered(pixels_.data(), W, H, 470, 84, "PREV", 14, t.ink);
				scuba::DrawCard(pixels_.data(), W, H, 528, 64, 100, 40, 8, t.border, t.cardAlt, 1);
				f.draw_centered(pixels_.data(), W, H, 578, 84, "NEXT", 14, t.ink);
				scuba::DrawCard(pixels_.data(), W, H, 12, SKETCH_Y0, 616, SKETCH_H, 10, t.border, t.card, 2);
				if (note_lines_.empty()) {
					f.draw_centered(pixels_.data(), W, H, 320, 265, "No notes file found.", 18, t.dim);
					f.draw_centered(pixels_.data(), W, H, 320, 300, "Put a .txt file in userdata/notes/<game>.txt or notes.txt", 13, t.dim);
				} else {
					int max_s = std::max(0, (int)note_lines_.size() - 14);
					if (note_scroll_ > max_s) note_scroll_ = max_s;
					for (int i = 0; i < 14 && (note_scroll_ + i) < (int)note_lines_.size(); ++i) {
						f.draw_left(pixels_.data(), W, H, 26, SKETCH_Y0 + 18 + i * 24, note_lines_[note_scroll_ + i].c_str(), 14, t.ink, W - 52);
					}
				}
			}
		} else if (page == PAGE_KEYBOARD) {
			auto bs = build_kb_buttons();
			for (const auto &b : bs) {
				bool active = (b.key == SK_SHIFT && shift_on) || (b.key == SK_CTRL && ctrl_on) || (b.key == SK_ALT && alt_on);
				bool special = (b.key < 0);
				uint32_t bg = active ? t.accent : (b.key == SK_ENTER ? t.accent : (special ? t.cardAlt : t.card));
				uint32_t fg = (active || b.key == SK_ENTER) ? t.accentInk : t.ink;
				scuba::DrawCard(pixels_.data(), W, H, b.x, b.y, b.w, b.h, 8, active ? t.accent : t.border, bg, 1);
				if (b.label) {
					f.draw_centered(pixels_.data(), W, H, b.x + b.w / 2, b.y + b.h / 2, b.label, special ? 14 : 18, fg);
				} else {
					char ch[2] = { (char)b.key, 0 };
					f.draw_centered(pixels_.data(), W, H, b.x + b.w / 2, b.y + b.h / 2, ch, 20, fg);
				}
			}
		} else {
			struct ActDraw { int x, y, w, h; const char *lbl; bool accent; };
			const char *ff_lbl = (g_scubavm_ffwd == 1) ? "SPEED: 2x" : (g_scubavm_ffwd == 2 ? "SPEED: 3x" : "FFWD (1x)");
			const ActDraw kDraw[] = {
				{  14,  84, 298, 76, "GAME MENU (F5)",      true },
				{ 328,  84, 298, 76, "QUICK SAVE (F5)",     false },
				{  14, 174, 298, 76, "SKIP LINE (.)",       false },
				{ 328, 174, 298, 76, "SKIP CUTSCENE (ESC)", false },
				{  14, 264, 298, 76, "PAUSE (SPACE)",       false },
				{ 328, 264, 298, 76, "INVENTORY (I)",       false },
				{  14, 366, 194, 86, ff_lbl,                g_scubavm_ffwd > 0 },
				{ 222, 366, 196, 86, "SCREENSHOT",          false },
				{ 432, 366, 194, 86, "QUIT",                false },
			};
			for (const auto &b : kDraw) {
				scuba::DrawCard(pixels_.data(), W, H, b.x, b.y, b.w, b.h, 12, b.accent ? t.accent : t.border, b.accent ? t.accent : t.card, 2);
				f.draw_centered(pixels_.data(), W, H, b.x + b.w / 2, b.y + b.h / 2, b.lbl, 19, b.accent ? t.accentInk : t.ink);
			}
		}
	}
};

} // namespace scubavm
