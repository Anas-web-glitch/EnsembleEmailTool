"""EnsembleEmailTool — universal site-case emailer.

Paste site IDs -> finds each site's open 'Ensemble issue' Salesforce case,
resolves To/CC per the recipient picker, renders a saved/custom template,
sends via Salesforce emailSimple (org-wide support@ sender, logged on case).

Recipient picker (set before Fetch):
  To:  Installer/company | Homeowner (owner for Residential, host for PPA)
       | Custom (free text)
  CC:  [] installer/company chain   [] owner+host   [] custom box
"""

import os, sys, json, queue, threading, tkinter as tk
from tkinter import ttk, messagebox, filedialog

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import scraper, sf_email, sf_login

# ── theme ────────────────────────────────────────────────────
BG      = '#0f172a'
PANEL   = '#1e293b'
PANEL2  = '#273549'
FG      = '#e2e8f0'
MUTED   = '#94a3b8'
ACCENT  = '#f97316'
ACCENT2 = '#fb923c'
GREEN   = '#22c55e'
RED     = '#ef4444'
FONT    = ('Segoe UI', 10)
FONT_B  = ('Segoe UI Semibold', 10)
FONT_H  = ('Segoe UI Semibold', 15)

def _desktop():
    for p in (os.path.expanduser(r'~\OneDrive - Enphase Energy\Desktop'),
              os.path.expanduser(r'~\Desktop')):
        if os.path.isdir(p):
            return p
    return os.path.dirname(os.path.abspath(__file__))


class TemplateBar:
    """Named subject+body templates persisted to a JSON file."""
    def __init__(self, store_file, default_name, default_subject, default_body):
        self.file = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                 store_file)
        self.default_name = default_name
        try:
            self.templates = json.load(open(self.file))
        except Exception:
            self.templates = {}
        if default_name not in self.templates:
            self.templates[default_name] = {
                'subject': default_subject,
                'body': default_body.rstrip('\n')}

    def _persist(self):
        try:
            json.dump(self.templates, open(self.file, 'w'), indent=1)
        except Exception:
            pass

    def build(self, parent, subj_w, body_w, log, on_load=None):
        self.subj_w, self.body_w = subj_w, body_w
        self._log, self._on_load = log, on_load
        ttk.Label(parent, text='Template:', style='Panel.TLabel',
                  font=FONT_B).pack(side='left')
        self.var = tk.StringVar(value=self.default_name)
        self.combo = ttk.Combobox(parent, textvariable=self.var,
                                  values=sorted(self.templates),
                                  state='normal', font=FONT)
        self.combo.pack(side='left', fill='x', expand=True, padx=6)
        self.combo.bind('<<ComboboxSelected>>', lambda e: self.load())
        for txt, fn, w in (('Load', self.load, 6), ('Save', self.save, 6),
                           ('Del', self.delete, 5)):
            ttk.Button(parent, text=txt, width=w, command=fn).pack(side='left', padx=2)

    def load(self):
        t = self.templates.get(self.var.get())
        if not t:
            return
        self.subj_w.delete(0, 'end'); self.subj_w.insert(0, t.get('subject', ''))
        self.body_w.delete('1.0', 'end'); self.body_w.insert('1.0', t.get('body', ''))
        self._log(f'Template loaded: {self.var.get()}')
        if self._on_load:
            self._on_load()

    def save(self):
        name = self.var.get().strip()
        if not name:
            messagebox.showinfo('SfEmail', 'Type a template name first.')
            return
        self.templates[name] = {'subject': self.subj_w.get(),
                                'body': self.body_w.get('1.0', 'end').rstrip('\n')}
        self._persist()
        self.combo['values'] = sorted(self.templates)
        self._log(f'Template saved: {name}')

    def delete(self):
        name = self.var.get()
        if name == self.default_name:
            messagebox.showinfo('SfEmail', 'Default template cannot be deleted.')
            return
        if name in self.templates:
            del self.templates[name]
            self._persist()
            self.combo['values'] = sorted(self.templates)
            self.var.set(self.default_name)
            self.load()
            self._log(f'Template deleted: {name}')


class RecipientPicker(ttk.Frame):
    """To radio + CC checkboxes. get_options() -> (to_kind, cc_opts)."""
    def __init__(self, parent, default_to='homeowner', **kw):
        super().__init__(parent, style='Panel.TFrame', **kw)
        self.to_var = tk.StringVar(value=default_to)
        self.cc_installer = tk.BooleanVar(value=True)
        self.cc_homeowner = tk.BooleanVar(value=False)
        self.cc_custom    = tk.BooleanVar(value=False)

        row1 = ttk.Frame(self, style='Panel.TFrame'); row1.pack(anchor='w')
        ttk.Label(row1, text='To:', style='Panel.TLabel',
                  font=FONT_B).pack(side='left')
        for label, val in (('Installer/company', 'installer'),
                           ('Homeowner', 'homeowner'),
                           ('Custom', 'custom')):
            tk.Radiobutton(row1, text=label, variable=self.to_var, value=val,
                           bg=PANEL, fg=FG, selectcolor=PANEL,
                           activebackground=PANEL, activeforeground=FG,
                           font=FONT).pack(side='left', padx=6)
        self.to_custom = ttk.Entry(row1, width=30, font=FONT)
        self.to_custom.pack(side='left', padx=4)
        self.to_custom.insert(0, '')
        tk.Label(row1, text='<- custom email', bg=PANEL, fg=MUTED,
                 font=('Segoe UI', 8)).pack(side='left')

        row2 = ttk.Frame(self, style='Panel.TFrame'); row2.pack(anchor='w', pady=(4, 0))
        ttk.Label(row2, text='CC:', style='Panel.TLabel',
                  font=FONT_B).pack(side='left')
        for label, var in (('installer/company', self.cc_installer),
                           ('owner+homeowner', self.cc_homeowner),
                           ('custom', self.cc_custom)):
            tk.Checkbutton(row2, text=label, variable=var,
                           bg=PANEL, fg=FG, selectcolor=PANEL,
                           activebackground=PANEL, activeforeground=FG,
                           font=FONT).pack(side='left', padx=6)
        self.cc_extra = ttk.Entry(row2, width=30, font=FONT)
        self.cc_extra.pack(side='left', padx=4)
        tk.Label(row2, text='<- extra CC, comma-sep', bg=PANEL, fg=MUTED,
                 font=('Segoe UI', 8)).pack(side='left')

    def get_options(self):
        to_kind = self.to_var.get()
        if to_kind == 'custom':
            to_kind = self.to_custom.get().strip()
        extras = [e.strip() for e in self.cc_extra.get().split(',') if e.strip()]
        return to_kind, {
            'installer': self.cc_installer.get(),
            'homeowner': self.cc_homeowner.get(),
            'custom':    extras if self.cc_custom.get() else [],
            'extra':     extras,   # always-include regardless of checkbox
        }


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title('Ensemble Email — Site Case Notifier')
        sw = self.winfo_screenwidth(); sh = self.winfo_screenheight()
        w, h = min(1380, sw - 40), min(int(sh * 0.88), sh - 80)
        self.geometry(f'{w}x{h}+{(sw-w)//2}+{(sh-h)//2}')
        self.minsize(1050, 640)
        self.configure(bg=BG)
        self.q = queue.Queue()
        self.recs = {}
        self.checked = set()
        self.sent_results = {}
        self.busy = False
        self.test_mode = tk.BooleanVar(value=True)
        self.tplbar = TemplateBar('templates.json', 'Default',
                                  sf_email.DB_SUBJECT_TMPL, sf_email.DB_BODY_TMPL)
        self._style()
        self._build()
        self.after(120, self._poll)
        self.after(300, self._check_sessions_bg)

    def _style(self):
        st = ttk.Style(self)
        st.theme_use('clam')
        st.configure('.', background=BG, foreground=FG, font=FONT,
                     fieldbackground=PANEL, bordercolor=PANEL)
        st.configure('TFrame', background=BG)
        st.configure('Panel.TFrame', background=PANEL)
        st.configure('TLabel', background=BG, foreground=FG)
        st.configure('Muted.TLabel', foreground=MUTED)
        st.configure('Panel.TLabel', background=PANEL, foreground=FG)
        st.configure('Chip.TLabel', background=PANEL2, foreground=MUTED,
                     font=FONT_B, padding=(10, 3))
        st.configure('ChipOk.TLabel', background=PANEL2, foreground=GREEN,
                     font=FONT_B, padding=(10, 3))
        st.configure('ChipBad.TLabel', background=PANEL2, foreground=RED,
                     font=FONT_B, padding=(10, 3))
        st.configure('TButton', background=PANEL2, foreground=FG,
                     padding=(12, 6), font=FONT_B, borderwidth=0)
        st.map('TButton', background=[('active', '#334155'), ('disabled', PANEL)],
               foreground=[('disabled', MUTED)])
        st.configure('Accent.TButton', background=ACCENT, foreground='white',
                     font=('Segoe UI Semibold', 11), padding=(18, 8))
        st.map('Accent.TButton', background=[('active', ACCENT2), ('disabled', PANEL)],
               foreground=[('disabled', MUTED)])
        st.configure('TEntry', fieldbackground=PANEL, foreground=FG,
                     insertcolor=FG)
        st.configure('TCombobox', fieldbackground=PANEL2, foreground=FG,
                     insertcolor=FG, arrowcolor=FG)
        self.option_add('*TCombobox*Listbox*Background', PANEL2)
        self.option_add('*TCombobox*Listbox*Foreground', FG)
        self.option_add('*TCombobox*Listbox*selectBackground', ACCENT)
        st.configure('Treeview', background=PANEL, fieldbackground=PANEL,
                     foreground=FG, rowheight=24, borderwidth=0)
        st.configure('Treeview.Heading', background=PANEL2, foreground=FG,
                     font=FONT_B, padding=(6, 5))
        st.map('Treeview', background=[('selected', '#1d4ed8')])
        st.configure('TProgressbar', background=ACCENT, troughcolor=PANEL2,
                     borderwidth=0, thickness=8)

    def _build(self):
        head = tk.Frame(self, bg=PANEL, height=58)
        head.pack(fill='x'); head.pack_propagate(False)
        tk.Label(head, text='En', bg=ACCENT, fg='white',
                 font=('Segoe UI Black', 20), padx=10).pack(side='left', padx=(14, 8), pady=10)
        tk.Label(head, text='Ensemble Email', bg=PANEL, fg=FG,
                 font=FONT_H).pack(side='left')
        tk.Label(head, text='  Ensemble issue cases — universal recipients',
                 bg=PANEL, fg=MUTED, font=FONT).pack(side='left', pady=(6, 0))
        self.chip_sf = ttk.Label(head, text='Salesforce —', style='Chip.TLabel')
        self.chip_en = ttk.Label(head, text='Enlighten —', style='Chip.TLabel')
        self.chip_sf.pack(side='right', padx=(4, 14), pady=14)
        self.chip_en.pack(side='right', padx=4, pady=14)
        ttk.Button(head, text='SF Login', width=9,
                   command=self._sf_login).pack(side='right', padx=2)
        ttk.Button(head, text='Enlighten Login', width=14,
                   command=self._en_login).pack(side='right', padx=2)

        self._foot = foot = tk.Frame(self, bg=PANEL, height=54)
        foot.pack(fill='x', side='bottom'); foot.pack_propagate(False)
        self.chk_test = tk.Checkbutton(
            foot, text='TEST MODE — send all to me', variable=self.test_mode,
            bg=PANEL, fg='#facc15', selectcolor=PANEL, activebackground=PANEL,
            activeforeground='#facc15', font=FONT_B)
        self.chk_test.pack(side='left', padx=14)
        self.ent_test = ttk.Entry(foot, width=30, font=FONT)
        self.ent_test.pack(side='left', padx=2)
        self.ent_test.insert(0, 'aameer@enphaseenergy.com')
        self.btn_send = ttk.Button(foot, text='SEND EMAILS', style='Accent.TButton',
                                   command=self._send)
        self.btn_send.pack(side='right', padx=14, pady=9)
        ttk.Button(foot, text='Export Excel', command=self._export).pack(side='right', padx=4)
        self.btn_log = ttk.Button(foot, text='Show Log', width=9,
                                  command=self._toggle_log)
        self.btn_log.pack(side='right', padx=4)
        self.prog = ttk.Progressbar(foot, mode='determinate', length=220)
        self.prog.pack(side='right', padx=10)
        self.lbl_status = ttk.Label(foot, text='Ready', style='Panel.TLabel')
        self.lbl_status.pack(side='left', padx=8)

        body = ttk.Frame(self)
        body.pack(fill='both', expand=True, padx=12, pady=(10, 4))
        body.columnconfigure(0, weight=0, minsize=240)
        body.columnconfigure(1, weight=1)
        body.rowconfigure(0, weight=1)

        left = ttk.Frame(body, style='Panel.TFrame', padding=10)
        left.grid(row=0, column=0, sticky='nsew', padx=(0, 8))
        ttk.Label(left, text='Site IDs', style='Panel.TLabel', font=FONT_B).pack(anchor='w')
        ttk.Label(left, text='one per line — open Ensemble\nissue case found per site',
                  style='Muted.TLabel').pack(anchor='w')
        self.txt_ids = tk.Text(left, width=26, bg=PANEL2, fg=FG, insertbackground=FG,
                               relief='flat', font=('Consolas', 10), wrap='none')
        self.txt_ids.pack(fill='both', expand=True, pady=(6, 8))
        ttk.Button(left, text='Paste', command=lambda: self.txt_ids.insert(
            'end', self.clipboard_get() + '\n')).pack(fill='x', pady=2)
        ttk.Button(left, text='Fetch Preview', style='Accent.TButton',
                   command=self._fetch).pack(fill='x', pady=(8, 2))

        right = ttk.Frame(body)
        right.grid(row=0, column=1, sticky='nsew')
        right.rowconfigure(1, weight=1); right.columnconfigure(0, weight=1)

        self.picker = RecipientPicker(right)
        self.picker.grid(row=0, column=0, sticky='ew', pady=(0, 6))

        self._pane = tk.PanedWindow(right, orient='vertical', bg=BG,
                                  sashwidth=6, sashrelief='flat',
                                  sashpad=2, handlesize=0)
        self._pane.grid(row=1, column=0, sticky='nsew')

        tf = ttk.Frame(self._pane, style='Panel.TFrame', padding=8)
        tf.rowconfigure(1, weight=1); tf.columnconfigure(0, weight=1)
        top = ttk.Frame(tf, style='Panel.TFrame')
        top.grid(row=0, column=0, columnspan=2, sticky='ew')
        ttk.Label(top, text='Recipients', style='Panel.TLabel',
                  font=FONT_B).pack(side='left')
        ttk.Button(top, text='All', width=5, command=self._sel_all).pack(side='right', padx=2)
        ttk.Button(top, text='None', width=6, command=self._sel_none).pack(side='right', padx=2)
        ttk.Button(top, text='Remove', width=8, command=self._remove_sel).pack(side='right', padx=2)

        cols = ('sel', 'site', 'case', 'issue', 'to', 'cc', 'status')
        self.tree = ttk.Treeview(tf, columns=cols, show='headings', height=8)
        for c, w, t in (('sel', 34, ''), ('site', 80, 'Site ID'), ('case', 90, 'Case #'),
                        ('issue', 150, 'Issue Type'), ('to', 230, 'To'),
                        ('cc', 230, 'CC'), ('status', 120, 'Status')):
            self.tree.heading(c, text=t)
            self.tree.column(c, width=w, anchor='w',
                             stretch=(c in ('to', 'cc', 'issue')))
        self.tree.grid(row=1, column=0, sticky='nsew', pady=(6, 0))
        sb = ttk.Scrollbar(tf, orient='vertical', command=self.tree.yview)
        sb.grid(row=1, column=1, sticky='ns', pady=(6, 0))
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.bind('<Button-1>', self._toggle)
        self.tree.bind('<<TreeviewSelect>>', lambda e: self._show_preview())
        self.tree.tag_configure('ok', foreground=GREEN)
        self.tree.tag_configure('bad', foreground=RED)
        self.tree.tag_configure('warn', foreground='#facc15')
        self._pane.add(tf, minsize=120)

        lower = ttk.Frame(self._pane)
        lower.rowconfigure(0, weight=1)
        lower.columnconfigure(0, weight=4); lower.columnconfigure(1, weight=3)
        self._pane.add(lower, minsize=200)

        tm = ttk.Frame(lower, style='Panel.TFrame', padding=(10, 8))
        tm.grid(row=0, column=0, sticky='nsew', padx=(0, 4))
        tm.rowconfigure(2, weight=1); tm.columnconfigure(1, weight=1)
        tbf = ttk.Frame(tm, style='Panel.TFrame')
        tbf.grid(row=0, column=0, columnspan=3, sticky='ew', pady=(0, 6))

        ttk.Label(tm, text='Subject:', style='Panel.TLabel').grid(row=1, column=0, sticky='w')
        self.ent_subj = ttk.Entry(tm, font=FONT)
        self.ent_subj.grid(row=1, column=1, sticky='ew', padx=(6, 6))
        self.ent_subj.insert(0, sf_email.DB_SUBJECT_TMPL)
        ttk.Button(tm, text='Reset', width=7,
                   command=self._reset_tmpl).grid(row=1, column=2)

        ttk.Label(tm, text='Body:', style='Panel.TLabel').grid(
            row=2, column=0, sticky='nw', pady=(8, 0))
        bf = tk.Frame(tm, bg=PANEL2)
        bf.grid(row=2, column=1, columnspan=2, sticky='nsew', padx=(6, 0), pady=(8, 0))
        bf.rowconfigure(0, weight=1); bf.columnconfigure(0, weight=1)
        self.txt_body = tk.Text(bf, bg=PANEL2, fg=FG, insertbackground=FG,
                                relief='flat', font=('Segoe UI', 10), wrap='word',
                                padx=8, pady=6, spacing1=2, spacing3=2)
        bsb = ttk.Scrollbar(bf, orient='vertical', command=self.txt_body.yview)
        self.txt_body.configure(yscrollcommand=bsb.set)
        self.txt_body.grid(row=0, column=0, sticky='nsew')
        bsb.grid(row=0, column=1, sticky='ns')
        self.txt_body.insert('1.0', sf_email.DB_BODY_TMPL)
        self.tplbar.build(tbf, self.ent_subj, self.txt_body,
                          self._log, self._show_preview)
        hints = tk.Frame(tm, bg=PANEL)
        hints.grid(row=3, column=0, columnspan=3, sticky='ew', pady=(4, 0))
        tk.Label(hints, text='Fields:  {site_id}  {site_name}  {site_address}  '
                             '{case_number}  {issue_type}  {greeting}  '
                             '{owner_name}  {host_name}  {scheduling_link}',
                 bg=PANEL, fg=MUTED, font=('Segoe UI', 8)).pack(side='left', padx=2)

        pv = ttk.Frame(lower, style='Panel.TFrame', padding=(10, 8))
        pv.grid(row=0, column=1, sticky='nsew', padx=(4, 0))
        pv.rowconfigure(1, weight=1); pv.columnconfigure(0, weight=1)
        ttk.Label(pv, text='Email Preview', style='Panel.TLabel',
                  font=FONT_B).grid(row=0, column=0, sticky='w', pady=(0, 6))
        ttk.Label(pv, text='(select a row above)', style='Muted.TLabel').grid(
            row=0, column=0, sticky='e')
        pvf = tk.Frame(pv, bg=PANEL2)
        pvf.grid(row=1, column=0, sticky='nsew')
        pvf.rowconfigure(0, weight=1); pvf.columnconfigure(0, weight=1)
        self.txt_prev = tk.Text(pvf, bg=PANEL2, fg=FG, relief='flat', wrap='word',
                                font=('Segoe UI', 10), state='disabled',
                                padx=8, pady=6, spacing1=2, spacing3=2)
        psb = ttk.Scrollbar(pvf, orient='vertical', command=self.txt_prev.yview)
        self.txt_prev.configure(yscrollcommand=psb.set)
        self.txt_prev.grid(row=0, column=0, sticky='nsew')
        psb.grid(row=0, column=1, sticky='ns')

        self._log_visible = False
        self._log_frame = ttk.Frame(self, style='Panel.TFrame', padding=(8, 4))
        self._log_frame.columnconfigure(0, weight=1)
        self._log_frame.rowconfigure(1, weight=1)
        log_hdr = ttk.Frame(self._log_frame, style='Panel.TFrame')
        log_hdr.grid(row=0, column=0, sticky='ew')
        ttk.Label(log_hdr, text='Log', style='Panel.TLabel', font=FONT_B).pack(side='left')
        ttk.Button(log_hdr, text='X Close', width=8,
                   command=self._toggle_log).pack(side='right')
        self.txt_log = tk.Text(self._log_frame, bg='#0b1120', fg='#a7f3d0',
                               relief='flat', font=('Consolas', 9),
                               state='disabled', wrap='word', height=8)
        self.txt_log.grid(row=1, column=0, sticky='nsew', pady=(4, 0))

    # ── helpers ──────────────────────────────────────────────
    def _toggle_log(self):
        self._log_visible = not self._log_visible
        if self._log_visible:
            self._log_frame.pack(fill='x', side='bottom', before=self._foot)
            self.btn_log.configure(text='Hide Log')
        else:
            self._log_frame.pack_forget()
            self.btn_log.configure(text='Show Log')

    def _log(self, msg):
        self.txt_log.configure(state='normal')
        self.txt_log.insert('end', msg + '\n')
        self.txt_log.see('end')
        self.txt_log.configure(state='disabled')

    def _set_busy(self, b, status=None):
        self.busy = b
        self.btn_send.configure(state='disabled' if b else 'normal')
        if status:
            self.lbl_status.configure(text=status)

    def _run(self, fn):
        threading.Thread(target=fn, daemon=True).start()

    def _poll(self):
        try:
            while True:
                kind, *a = self.q.get_nowait()
                if kind == 'log':
                    self._log(a[0])
                elif kind == 'status':
                    self.lbl_status.configure(text=a[0])
                elif kind == 'prog':
                    self.prog['value'] = a[0]; self.prog['maximum'] = a[1]
                elif kind == 'row':
                    self._upsert_row(*a)
                elif kind == 'chips':
                    self._paint_chips(*a)
                elif kind == 'done':
                    self._set_busy(False, a[0])
                elif kind == 'err':
                    self._set_busy(False, 'Error')
                    messagebox.showerror('EnsembleEmail', a[0])
        except queue.Empty:
            pass
        self.after(120, self._poll)

    def _paint_chips(self, en, sf):
        self.chip_en.configure(text='Enlighten ●' if en else 'Enlighten ○',
                               style='ChipOk.TLabel' if en else 'ChipBad.TLabel')
        self.chip_sf.configure(text='Salesforce ●' if sf else 'Salesforce ○',
                               style='ChipOk.TLabel' if sf else 'ChipBad.TLabel')

    def _check_sessions_bg(self):
        def w():
            en = sf_login.enlighten_session_valid()
            sf = sf_login.sf_session_valid()
            self.q.put(('chips', en, sf))
            self.q.put(('log', f'Session check — Enlighten: {"OK" if en else "expired"}, '
                               f'Salesforce: {"OK" if sf else "expired"}'))
            if en:
                sf_email._init_scraper()
        self._run(w)

    def _en_login(self):
        self._set_busy(True, 'Enlighten login...')
        def w():
            ok = sf_login.enlighten_login(log=lambda m: self.q.put(('log', m)))
            self.q.put(('chips', ok, sf_login.sf_session_valid()))
            if ok:
                sf_email._init_scraper()
            self.q.put(('done', 'Ready'))
        self._run(w)

    def _sf_login(self):
        self._set_busy(True, 'Salesforce login...')
        def w():
            ok = sf_login.salesforce_login(log=lambda m: self.q.put(('log', m)))
            self.q.put(('chips', sf_login.enlighten_session_valid(), ok))
            self.q.put(('done', 'Ready'))
        self._run(w)

    # ── recipients ───────────────────────────────────────────
    def _to_cc(self, rec):
        to_kind, cc_opts = self.picker.get_options()
        to = sf_email.resolve_to(rec, to_kind)
        cc = sf_email.resolve_cc(rec, cc_opts, to)
        return to, cc

    def _mode_for(self):
        to_kind, _ = self.picker.get_options()
        return 'homeowner' if to_kind == 'homeowner' else 'installer'

    # ── table ────────────────────────────────────────────────
    def _site_ids(self):
        raw = self.txt_ids.get('1.0', 'end')
        ids, seen = [], set()
        for tok in raw.replace(',', '\n').split():
            t = tok.strip()
            if t.isdigit() and t not in seen:
                seen.add(t); ids.append(t)
        return ids

    def _upsert_row(self, site_id, rec=None, status=''):
        to_s, cc_s = '—', ''
        if rec and rec.get('case_id'):
            to, cc = self._to_cc(rec)
            to_s = ', '.join(to) or '—'
            cc_s = ', '.join(cc)
        tag = ''
        if status == 'SENT': tag = 'ok'
        elif status and ('CASE' in status or status in ('FAILED', 'NO EMAIL')): tag = 'bad'
        elif status: tag = 'warn'
        vals = ('☑' if site_id in self.checked else '☐', site_id,
                rec.get('case_number', '') if rec else '',
                rec.get('issue_type', '') if rec else '',
                to_s, cc_s, status)
        if self.tree.exists(site_id):
            self.tree.item(site_id, values=vals, tags=(tag,))
        else:
            self.tree.insert('', 'end', iid=site_id, values=vals, tags=(tag,))

    def _toggle(self, ev):
        if self.tree.identify_column(ev.x) != '#1':
            return
        iid = self.tree.identify_row(ev.y)
        if not iid:
            return
        if iid in self.checked:
            self.checked.discard(iid)
        else:
            self.checked.add(iid)
        vals = list(self.tree.item(iid, 'values'))
        vals[0] = '☑' if iid in self.checked else '☐'
        self.tree.item(iid, values=vals)
        return 'break'

    def _sel_all(self):
        for iid in self.tree.get_children():
            self.checked.add(iid)
            vals = list(self.tree.item(iid, 'values')); vals[0] = '☑'
            self.tree.item(iid, values=vals)

    def _sel_none(self):
        self.checked.clear()
        for iid in self.tree.get_children():
            vals = list(self.tree.item(iid, 'values')); vals[0] = '☐'
            self.tree.item(iid, values=vals)

    def _remove_sel(self):
        targets = [i for i in self.tree.get_children() if i in self.checked]
        if not targets:
            targets = list(self.tree.selection())
        for iid in targets:
            self.tree.delete(iid)
            self.checked.discard(iid)
            self.recs.pop(iid, None)
            self.sent_results.pop(iid, None)
        if targets:
            self._log(f'Removed {len(targets)} site(s)')

    def _reset_tmpl(self):
        self.ent_subj.delete(0, 'end')
        self.ent_subj.insert(0, sf_email.DB_SUBJECT_TMPL)
        self.txt_body.delete('1.0', 'end')
        self.txt_body.insert('1.0', sf_email.DB_BODY_TMPL)

    def _show_preview(self):
        sel = self.tree.selection()
        if not sel:
            return
        rec = self.recs.get(sel[0])
        if not rec or rec.get('db_skip'):
            return
        try:
            subj, body = sf_email.render(rec, self.ent_subj.get(),
                                         self.txt_body.get('1.0', 'end'),
                                         self._mode_for())
            to, cc = self._to_cc(rec)
            txt = (f'TO:  {", ".join(to) or "-"}\n'
                   f'CC:  {", ".join(cc) or "-"}\n'
                   f'CASE: {rec.get("case_number")} ({rec.get("issue_type")})\n'
                   f'SUBJECT: {subj}\n\n{body}')
        except Exception as e:
            txt = f'render error: {e}'
        self.txt_prev.configure(state='normal')
        self.txt_prev.delete('1.0', 'end')
        self.txt_prev.insert('1.0', txt)
        self.txt_prev.configure(state='disabled')

    # ── fetch ────────────────────────────────────────────────
    def _fetch(self):
        ids = self._site_ids()
        if not ids:
            messagebox.showinfo('EnsembleEmail', 'Paste at least one site ID.')
            return
        self._set_busy(True, f'Fetching {len(ids)} sites...')
        self.prog['value'] = 0; self.prog['maximum'] = len(ids)

        def w():
            from concurrent.futures import ThreadPoolExecutor
            if scraper.sess is None:
                scraper.load_session()
            n = [0]
            def one(sid):
                try:
                    info = sf_email.find_db_case_for_site(sid)
                    if info['open_count'] != 1:
                        return sid, {'site_id': sid, 'db_skip': True,
                                     'open_count': info['open_count']}
                    rec = sf_email.fetch_site_record(sid)
                    sf_email.resolve_company_by_name(rec)
                    rec['case_id'] = info['case_id']
                    rec['case_number'] = info['case_number']
                    rec['issue_type'] = info['issue_type']
                    rec['scheduling_link'] = info['scheduling_link']
                except Exception as e:
                    rec = {'site_id': sid, 'error': str(e),
                           'case_number': '', 'issue_type': ''}
                return sid, rec
            with ThreadPoolExecutor(max_workers=8) as ex:
                for sid, rec in ex.map(one, ids):
                    self.recs[sid] = rec
                    if rec.get('db_skip'):
                        st = ('NO OPEN CASE' if rec['open_count'] == 0
                              else f"{rec['open_count']} OPEN CASES")
                    elif rec.get('error'):
                        st = 'ERROR: ' + rec['error']
                    elif not self._to_cc(rec)[0]:
                        st = 'NO EMAIL'
                    else:
                        st = 'READY'
                        self.checked.add(sid)
                    self.q.put(('row', sid, rec, st))
                    n[0] += 1
                    self.q.put(('prog', n[0], len(ids)))
                    self.q.put(('status', f'Fetched {n[0]}/{len(ids)}'))
            skipped = sum(1 for r in self.recs.values() if r.get('db_skip'))
            self.q.put(('log', f'Fetched {len(ids)} sites. '
                               f'Skipped (0 or 2+ open cases): {skipped}'))
            self.q.put(('done', f'Ready — {len(ids)} sites loaded'))
        self._run(w)

    # ── send ─────────────────────────────────────────────────
    def _send(self):
        targets = [s for s in self.tree.get_children() if s in self.checked]
        if not targets:
            messagebox.showinfo('EnsembleEmail', 'No checked sites to send.')
            return
        test_addr = self.ent_test.get().strip() or 'aameer@enphaseenergy.com'
        mode = f'TEST (to {test_addr})' if self.test_mode.get() \
               else 'REAL (per To/CC picker)'
        if not messagebox.askyesno('EnsembleEmail',
                f'Send {len(targets)} email(s)?\nMode: {mode}\n'
                f'From: support@enphaseenergy.com'):
            return
        self._set_busy(True, f'Sending {len(targets)}...')
        self.prog['value'] = 0; self.prog['maximum'] = len(targets)
        subj_t = self.ent_subj.get()
        body_t = self.txt_body.get('1.0', 'end')
        test = self.test_mode.get()
        render_mode = self._mode_for()

        def w():
            ok = fail = 0
            for i, sid in enumerate(targets):
                rec = self.recs.get(sid) or {}
                to, cc = self._to_cc(rec)
                if not to or rec.get('db_skip'):
                    self.sent_results[sid] = ('SKIPPED', '')
                    self.q.put(('row', sid, rec, 'NO EMAIL'))
                    fail += 1
                    continue
                send_to = ''
                try:
                    subj, body = sf_email.render(rec, subj_t, body_t, render_mode)
                    if test:
                        send_to, cc, subj = [test_addr], [], '[TEST] ' + subj
                    else:
                        send_to = to
                    code, resp = sf_email.send_email(
                        send_to, cc, subj, body, related_case_id=rec.get('case_id'))
                    good = code == 200 and (not resp or resp[0].get('isSuccess'))
                    res = 'SENT' if good else f'HTTP {code}'
                except Exception as e:
                    res = f'FAILED: {e}'
                    good = False
                self.sent_results[sid] = (res, ', '.join(send_to))
                self.q.put(('row', sid, rec, res))
                self.q.put(('log', f'{sid}: {res}'))
                ok += good; fail += (not good)
                self.q.put(('prog', i + 1, len(targets)))
                self.q.put(('status', f'Sent {i+1}/{len(targets)}'))
            self.q.put(('log', f'Done. sent={ok} failed/skipped={fail}'))
            self.q.put(('done', f'Done — {ok} sent, {fail} failed/skipped'))
        self._run(w)

    # ── export ───────────────────────────────────────────────
    def _export(self):
        if not self.recs:
            messagebox.showinfo('EnsembleEmail', 'Nothing to export yet.')
            return
        path = filedialog.asksaveasfilename(
            initialdir=_desktop(), defaultextension='.xlsx',
            initialfile='EnsembleEmail_Results.xlsx',
            filetypes=[('Excel', '*.xlsx')])
        if not path:
            return
        try:
            import openpyxl
            from openpyxl.styles import Font, PatternFill
            wb = openpyxl.Workbook(); ws = wb.active; ws.title = 'Results'
            hdr = ['Site ID', 'Site Name', 'Case #', 'Issue Type', 'Address',
                   'To', 'CC', 'Sent To', 'Result', 'Notes']
            ws.append(hdr)
            for c in ws[1]:
                c.font = Font(bold=True, color='FFFFFF')
                c.fill = PatternFill('solid', fgColor='F97316')
            for sid in self.tree.get_children():
                rec = self.recs.get(sid, {})
                res, sent_to = self.sent_results.get(sid, ('', ''))
                to_s = cc_s = ''
                if not rec.get('db_skip'):
                    to, cc = self._to_cc(rec)
                    to_s, cc_s = ', '.join(to), ', '.join(cc)
                notes = rec.get('error') or \
                    ('skipped: %s open cases' % rec['open_count'] if rec.get('db_skip') else '')
                ws.append([sid, rec.get('site_name', ''),
                           rec.get('case_number', ''), rec.get('issue_type', ''),
                           rec.get('address', '').replace('\n', ', '),
                           to_s, cc_s, sent_to, res, notes])
                cell = ws.cell(ws.max_row, 9)
                cell.fill = PatternFill('solid', fgColor=
                    'C6EFCE' if res == 'SENT' else 'FFC7CE' if res else 'FFFFFF')
            for i, w in enumerate((10, 20, 10, 24, 40, 34, 34, 34, 10, 30), 1):
                ws.column_dimensions[openpyxl.utils.get_column_letter(i)].width = w
            ws.freeze_panes = 'A2'
            wb.save(path)
            self._log(f'Exported: {path}')
            messagebox.showinfo('EnsembleEmail', f'Saved:\n{path}')
        except Exception as e:
            messagebox.showerror('EnsembleEmail', f'Export failed: {e}')


if __name__ == '__main__':
    App().mainloop()
