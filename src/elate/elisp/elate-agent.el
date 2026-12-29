;;; elate-agent.el --- in-Emacs agent for elate sessions  -*- lexical-binding: t; -*-

;;; Commentary:

;; This file is loaded into every elate-managed Emacs.  It starts a
;; per-session server.el socket inside the session sandbox and provides
;; the RPC entry points the elate controller calls via `emacsclient
;; --eval'.
;;
;; Every RPC response is a base64-encoded UTF-8 JSON string.  This
;; sidesteps emacsclient's printing/escaping quirks entirely: the
;; controller only ever has to strip the surrounding quotes from a
;; string containing nothing but the base64 alphabet.

;;; Code:

(require 'server)
(require 'backtrace)
(require 'json)
(require 'seq)
(require 'subr-x)
(require 'help-fns)
(require 'ert)
(require 'profiler)
(require 'trace)

(defvar internal-when-entered-debugger)  ; eval.c (Emacs 28+)

;; Bound by `elate--lint-byte-compile' / `elate--lint-checkdoc'; the
;; defining libraries are required at runtime, not at compile time.
(defvar byte-compile-dest-file-function)
(defvar byte-compile-verbose)
(defvar byte-compile-log-buffer)
(defvar checkdoc-autofix-flag)
(defvar checkdoc-diagnostic-buffer)
(defvar checkdoc-create-error-function)

;; package.el is required at runtime by `elate-clean-install' (only
;; clean-install sessions pay for loading it).
(defvar package-alist)
(defvar package-user-dir)
(declare-function package-buffer-info "package")
(declare-function package-dir-info "package")
(declare-function package-tar-file-info "package")
(declare-function package-install-file "package")
(declare-function package-installed-p "package")
(declare-function package-version-join "package")
(declare-function package-desc-name "package")
(declare-function package-desc-reqs "package")
(declare-function package-desc-version "package")
(declare-function package-desc-dir "package")
(declare-function tar-mode "tar-mode")
(declare-function dired-mode "dired")
;; package-lint is OPTIONAL: only the opt-in `elate lint --package-lint'
;; path installs and requires it (`elate--ensure-package-lint').  These
;; declarations keep the agent byte-compiling clean without the package
;; on the build machine.
(defvar package-archives)
(defvar package-archive-contents)
(declare-function package-refresh-contents "package")
(declare-function package-install "package")
(declare-function package-lint-buffer "package-lint")

(defvar elate--clean-installed nil
  "Plists describing the packages `elate-clean-install' installed.
Most recent first; each is (:name :version :dir :warnings).")

(defvar elate-session-dir nil
  "Absolute path of this session's sandbox directory.
Set via --eval / generated init.el before this file is loaded.")

(defvar elate--in-request nil
  "Non-nil while a server request (an elate RPC) is being handled.
A native menu opened then cannot be answered: answering needs another
request, which is only served once this one returns.")

(defun elate--call-sans-debugger (fn &rest args)
  "Call FN on ARGS with the interactive error debugger disabled.
Installed as around-advice on server.el's request-handling entry
points: an error signalled there -- typically `server-send-string'
answering a client socket whose emacsclient was killed by a
controller-side timeout -- must never invoke the debugger inside the
process filter.  With `debug-on-error' non-nil (the minimal config
default) the debugger's recursive edit would block all further request
processing and permanently wedge the semantic channel.  RPC backtrace
capture is unaffected: `elate-rpc' re-binds `debug-on-error' around
its own handlers."
  (let ((debug-on-error nil)
        (debug-on-quit nil)
        (elate--in-request t))
    (apply fn args)))

(defvar native-comp-enable-subr-trampolines)

(defun elate--advise-primitive (symbol function)
  "Add FUNCTION as :around advice to the C primitive SYMBOL.
Emacs compiles a trampoline for that.  If it cannot, record why as an
init error and turn trampolines off: the advice then applies except for
calls from natively compiled Lisp."
  (condition-case err
      (let ((debug-on-error nil))
        (advice-add symbol :around function))
    (error
     (elate--record-init-error
      (list 'error
            (format "Emacs cannot compile native code, so advice on C \
functions such as `%s' does not reach natively compiled callers: %s"
                    symbol (error-message-string err))))
     (setq native-comp-enable-subr-trampolines nil)
     (advice-add symbol :around function))))

(defun elate-agent-init ()
  "Start the per-session server.el socket inside the sandbox."
  (unless elate-session-dir
    (error "elate-session-dir is not set"))
  (setq server-name "elate"
        server-use-tcp nil
        server-socket-dir (expand-file-name "server" elate-session-dir)
        server-client-instructions nil)
  ;; server.el requires the socket dir to exist with safe permissions.
  (make-directory server-socket-dir t)
  (set-file-modes server-socket-dir #o700)
  ;; Shield every server.el request-handling entry point from the
  ;; debugger: the filter itself, the deferred-pending path, and the
  ;; goto-toplevel continuation (the latter two also run from timers).
  (dolist (fn '(server-process-filter
                server--process-filter-all-pending
                server-execute-continuation))
    (when (fboundp fn)
      (advice-add fn :around #'elate--call-sans-debugger)))
  ;; Native menus/dialogs would block the session in their own event loop.
  (elate--advise-primitive 'x-popup-menu #'elate--intercept-x-popup-menu)
  (elate--advise-primitive 'x-popup-dialog #'elate--intercept-x-popup-dialog)
  (elate--advise-primitive 'yes-or-no-p #'elate--intercept-yes-or-no-p)
  (elate--advise-primitive 'message-box #'elate--intercept-message-box)
  (advice-add 'make-frame :around #'elate--title-new-frame)
  (elate--route-menu-keys)
  (server-start))

(defun elate--record-init-error (err)
  "Append ERR to the sandbox's init-error file for the controller to find."
  (when elate-session-dir
    (let ((inhibit-message t))
      (write-region (concat (error-message-string err) "\n") nil
                    (expand-file-name "init-error" elate-session-dir)
                    'append 'silent))))

(defmacro elate-guard (&rest body)
  "Evaluate BODY; record any error to the session's init-error file.
Used around user-supplied startup forms so a failing --eval/--load or
init file is reported by `elate start' instead of silently dropping the
session into the debugger."
  `(condition-case elate--guard-err
       (progn ,@body)
     (error (elate--record-init-error elate--guard-err) nil)))

;;;; Encoding helpers

(defun elate--clean-string (s)
  "S with every character `json-serialize' rejects replaced by U+FFFD.
Elisp strings may legally contain surrogate code points (e.g. from
\(string #xD800)) and raw eight-bit characters (any buffer visiting a
file with invalid UTF-8).  `json-serialize' signals on both, so every
string placed in an RPC payload is scrubbed here; otherwise a single
binary buffer would make `state'/`buffer' fail and the resulting error
text (containing the same bytes) would poison the echo area and every
subsequent snapshot."
  (let* ((s (if (multibyte-string-p s) s (string-to-multibyte s)))
         (len (length s))
         (i 0)
         (dirty nil))
    (while (and (< i len) (not dirty))
      (let ((c (aref s i)))
        (setq dirty (or (<= #xD800 c #xDFFF) (< #x10FFFF c))
              i (1+ i))))
    (if (not dirty)
        s                               ; common case: no copy
      (mapconcat (lambda (c)
                   (if (or (<= #xD800 c #xDFFF) (< #x10FFFF c))
                       "�"
                     (char-to-string c)))
                 s ""))))

(defun elate--clean (obj)
  "Deep copy of OBJ with every string passed through `elate--clean-string'."
  (cond ((stringp obj) (elate--clean-string obj))
        ((consp obj) (mapcar #'elate--clean obj))
        ((vectorp obj) (vconcat (mapcar #'elate--clean obj)))
        (t obj)))

(defun elate--encode (obj)
  "Serialize OBJ (a plist) to JSON and base64-encode it.
Strings are scrubbed of non-Unicode characters first, and an encoding
failure is itself converted into a structured error payload, so a
reply can never escape as a raw `json-serialize' error."
  (base64-encode-string
   (encode-coding-string
    (condition-case err
        (json-serialize (elate--clean obj))
      (error
       (json-serialize
        (list :ok :false
              :error (elate--clean-string
                      (format "elate: cannot encode RPC payload: %s"
                              (error-message-string err)))
              :backtrace :null))))
    'utf-8 t)
   t))

(defun elate--decode-string (b64)
  "Decode a base64-encoded UTF-8 string B64."
  (decode-coding-string (base64-decode-string b64) 'utf-8))

(define-error 'elate-unjsonable "value has no faithful JSON shape")

(defconst elate--json-max-depth 64
  "Recursion limit for `elate--json-value'.
Also the guard that turns a circular structure into a clean
`elate-unjsonable' signal instead of an endless walk.")

(defvar elate--json-nodes-left most-positive-fixnum
  "Remaining node budget for one `elate--json-value' conversion.
Bound by the caller (`elate--rpc-eval') so converting a huge value --
which runs outside the eval timeout -- gives up after a bounded amount
of work instead of walking millions of nodes only to be rejected by
the size cap anyway.")

(defun elate--json-value (obj depth)
  "OBJ as a `json-serialize'-ready value, or signal `elate-unjsonable'.
The eval --json-result converter: t stays true, nil becomes :null
\(JSON null -- nil's list/false/null ambiguity is resolved to null by
documented rule), symbols become their names (keywords keep the colon
in *value* position), keyword plists stay plists, alists and
string/symbol-keyed hash tables become keyword plists, and any other
proper list becomes an array.  Anything without a faithful JSON shape
\(buffers, markers, functions, non-finite floats, improper lists,
depth/cycle overflow) signals, and the caller falls back to the
printed representation -- a lossy partial conversion would just move
the string-surgery problem one level down."
  (when (> depth elate--json-max-depth)
    (signal 'elate-unjsonable (list "max depth (circular?)")))
  (when (<= (setq elate--json-nodes-left (1- elate--json-nodes-left)) 0)
    (signal 'elate-unjsonable (list "too many nodes")))
  (let ((d (1+ depth)))
    (cond
     ((eq obj t) t)
     ((null obj) :null)
     ((symbolp obj) (symbol-name obj))
     ((stringp obj) (elate--clean-string obj))
     ((integerp obj) obj)
     ((floatp obj)
      (if (or (isnan obj) (= obj 1.0e+INF) (= obj -1.0e+INF))
          (signal 'elate-unjsonable (list "non-finite float"))
        obj))
     ((vectorp obj)
      (vconcat (mapcar (lambda (x) (elate--json-value x d)) obj)))
     ((hash-table-p obj)
      ;; Keys of different types can normalize to the same name (symbol
      ;; `a' and string "a" both become :a); serializing would silently
      ;; keep just one entry, so detect the collision and fall back.
      (let (out seen)
        (maphash (lambda (k v)
                   (let ((key (elate--json-key k)))
                     (when (memq key seen)
                       (signal 'elate-unjsonable
                               (list "duplicate key after normalization")))
                     (push key seen)
                     (push (elate--json-value v d) out)
                     (push key out)))
                 obj)
        out))
     ((consp obj)
      (cond
       ((elate--json-plistp obj)
        (let (out)
          (while obj
            (push (car obj) out)
            (push (elate--json-value (cadr obj) d) out)
            (setq obj (cddr obj)))
          (nreverse out)))
       ((elate--json-alistp obj)
        (mapcan (lambda (pair)
                  (list (elate--json-key (car pair))
                        (elate--json-value (cdr pair) d)))
                obj))
       ((proper-list-p obj)
        (vconcat (mapcar (lambda (x) (elate--json-value x d)) obj)))
       (t (signal 'elate-unjsonable (list "improper list")))))
     (t (signal 'elate-unjsonable (list (format "%s" (type-of obj))))))))

(defun elate--json-key (k)
  "K as a plist keyword key, or signal `elate-unjsonable'."
  (cond ((keywordp k) k)
        ((symbolp k) (intern (concat ":" (symbol-name k))))
        ((stringp k) (intern (concat ":" (elate--clean-string k))))
        (t (signal 'elate-unjsonable (list "non-symbol/string key")))))

(defun elate--json-plistp (obj)
  "Whether OBJ is a proper plist with keyword keys."
  (let ((len (proper-list-p obj)))
    (and len (zerop (% len 2))
         (let ((ok t) (tail obj))
           (while (and ok tail)
             (setq ok (keywordp (car tail)) tail (cddr tail)))
           ok))))

(defun elate--json-alistp (obj)
  "Whether OBJ is a proper alist with non-keyword-symbol or string keys.
A keyword car disqualifies: an element like (:name ...) is a plist, so
its containing list is a *list of plists* (records) that must convert
element-wise to an array of objects -- treating it as one alist would
mapcan the records together and silently drop all but the first."
  (and (proper-list-p obj)
       (let ((ok t) (tail obj))
         (while (and ok tail)
           (let ((e (car tail)))
             (setq ok (and (consp e)
                           (or (and (symbolp (car e))
                                    (not (keywordp (car e))))
                               (stringp (car e))))
                   tail (cdr tail))))
         ok)))

(defun elate--jnull (x)
  "X, or :null when X is nil (JSON null)."
  (or x :null))

(defun elate--jbool (x)
  "X as a JSON boolean: t or :false."
  (if x t :false))

(defun elate--clip-string (s limit)
  "S truncated to LIMIT characters with a marker appended, or S itself."
  (if (and (stringp s) (> (length s) limit))
      (concat (substring s 0 limit)
              (format "...[truncated, %d chars total]" (length s)))
    s))

;;;; RPC dispatcher

(defun elate--rearm-debugger ()
  "Allow the next error to invoke the debugger (i.e. our capture) again.
Entering the debugger normally suppresses re-entry until new user
input arrives; RPC traffic produces no input events, so without this
reset only the first error per input-event window would be captured."
  (when (boundp 'internal-when-entered-debugger)
    (setq internal-when-entered-debugger -1)))

(defvar elate--debug-on-quit nil
  "The session's own value of `debug-on-quit'.
SIGUSR2 (`elate interrupt') turns the variable on for good, and with it
on, C-g at a prompt opens the debugger.  \"debug abort\" restores this
value.  `elate-rpc' records it at recursion depth 0, but never for
\"ping\" and \"debug\", which `elate interrupt' sends after the signal,
and at any depth for \"emacs-info\", which only `elate start' sends.")

(defun elate-rpc (fn &rest args)
  "Dispatch RPC call FN (a string) with ARGS; return base64 JSON.
Errors are reported as {ok: false, error, backtrace}."
  (when (or (equal fn "emacs-info")
            (and (zerop (recursion-depth))
                 (not (member fn '("ping" "debug")))))
    ;; `elate--call-sans-debugger' binds the variable around every RPC.
    (setq elate--debug-on-quit (default-toplevel-value 'debug-on-quit)))
  (elate--encode
   (let ((bt nil))
     (letrec ((capture
               (lambda (&rest _args)
                 (elate--rearm-debugger)
                 (unless bt
                   (setq bt (elate--backtrace-string
                             capture
                             (lambda (fr)
                               (eq (backtrace-frame-fun fr) 'elate-rpc))))))))
       ;; `debug-on-error' is re-enabled here so the `(debug error)'
       ;; handlers reliably invoke CAPTURE: the server-filter advice
       ;; disables it, and bare (-Q) configs never had it.
       (let ((debugger capture)
             (debug-on-error t))
         (condition-case err
             (let ((sym (intern-soft (concat "elate--rpc-" fn))))
               (unless (and sym (fboundp sym))
                 (error "elate: unknown RPC function %S" fn))
               (list :ok t :data (apply sym args)))
           ((debug error) (list :ok :false
                                :error (error-message-string err)
                                :backtrace (elate--jnull bt)))))))))

;;;; Introspection helpers

(defun elate--current-buffer ()
  "The buffer a user would consider current: the selected window's buffer."
  (window-buffer (selected-window)))

(defun elate--resolve-buffer (name)
  "Buffer named NAME (a string), or the current buffer when NAME is nil.
Errors when NAME is given but no such buffer exists."
  (if (and name (stringp name))
      (or (get-buffer name) (error "elate: no buffer named %S" name))
    (elate--current-buffer)))

(defun elate--selected-candidate ()
  "The candidate selected in vertico or in *Completions*, or nil."
  (ignore-errors
    (let* ((win (get-buffer-window "*Completions*" 0))
           (buf (and win (window-buffer win)))
           (candidate
            (cond ((local-variable-p 'vertico--index)
                   (and (>= (symbol-value 'vertico--index) 0)
                        (funcall (intern "vertico--candidate"))))
                  ((and buf (eq (buffer-local-value
                                 'completion-reference-buffer buf)
                                (current-buffer)))
                   (get-text-property (window-point win)
                                      'completion--string buf)))))
      (and (stringp candidate) (substring-no-properties candidate)))))

(defun elate--minibuffer-completions ()
  "Completion candidates plist for the current minibuffer, or nil.
Capped at 50 candidates, in the order of the completion table, which is
not the order a completion UI shows; :truncated says whether more exist.
:selected is the selected one, if any, as the UI would insert it.  Never
signals: a broken completion table must not take `state' down."
  (condition-case nil
      (when minibuffer-completion-table
        (let* ((contents (minibuffer-contents-no-properties))
               (comps (completion-all-completions
                       contents
                       minibuffer-completion-table
                       minibuffer-completion-predicate
                       (length contents)))
               (selected (elate--selected-candidate))
               (out nil)
               (n 0))
          ;; COMPS is an improper list (the last cdr is the base size).
          (while (and (consp comps) (< n 50))
            (push (substring-no-properties (car comps)) out)
            (setq comps (cdr comps)
                  n (1+ n)))
          (append (and selected (list :selected selected))
                  (list :candidates (vconcat (nreverse out))
                        :truncated (elate--jbool (consp comps))))))
    (error nil)))

(defun elate--minibuffer-info ()
  "Plist describing the active minibuffer, or :null."
  (let ((win (active-minibuffer-window)))
    (if (not win)
        :null
      (with-current-buffer (window-buffer win)
        (append
         (list :prompt (elate--jnull (minibuffer-prompt))
               :contents (minibuffer-contents-no-properties)
               :depth (minibuffer-depth))
         (let ((comp (elate--minibuffer-completions)))
           (and comp (list :completions comp))))))))

(defun elate--minor-mode-variable (sym)
  "The state variable of minor mode SYM, or nil when it cannot be resolved.
Usually the variable is SYM itself; a mode defined with a :variable
keyword (e.g. `auto-fill-mode', whose state lives in the variable
`auto-fill-function') is resolved through the variable's
`:minor-mode-function' property."
  (if (boundp sym)
      sym
    (let (var)
      (dolist (entry minor-mode-alist)
        (let ((v (car-safe entry)))
          (when (and (not var) (symbolp v)
                     (eq (get v :minor-mode-function) sym))
            (setq var v))))
      var)))

(defun elate--active-minor-modes (buf)
  "Vector of enabled minor mode names in BUF."
  (with-current-buffer buf
    (let (modes)
      (dolist (m minor-mode-list)
        (let ((var (elate--minor-mode-variable m)))
          (when (and var (boundp var) (symbol-value var))
            (push (symbol-name m) modes))))
      (vconcat (nreverse modes)))))

(defun elate--backtrace-string (&optional base cut-pred)
  "Render the current backtrace as a string, or nil on failure.
BASE, if non-nil, is the innermost function whose callees to discard
\(its own frame is dropped too).  Frames at and below the first frame
satisfying CUT-PRED are dropped as elate machinery."
  (condition-case nil
      (let* ((frames (backtrace-get-frames (or base 'elate--backtrace-string)))
             (frames (if base (cdr frames) frames))
             (cut (and cut-pred (seq-position frames nil
                                              (lambda (fr _) (funcall cut-pred fr)))))
             (frames (if cut (seq-take frames cut) frames))
             (print-length 50)
             (print-level 8))
        (backtrace-to-string frames))
    (error nil)))

(defconst elate--max-frame-args 16 "Cap on printed args per backtrace frame.")
(defconst elate--max-frames 100 "Cap on captured structured backtrace frames.")

(defun elate--backtrace-frames (&optional base cut-pred)
  "Structured backtrace: a vector of (:fun :args) plists, or :null.
Same BASE / CUT-PRED discipline as `elate--backtrace-string'.  Each
frame's :fun is the printed function and :args a vector of printed
argument strings (capped); a frame whose args are not a proper list
reports :args :null."
  (condition-case nil
      (let* ((frames (backtrace-get-frames (or base 'elate--backtrace-frames)))
             (frames (if base (cdr frames) frames))
             (cut (and cut-pred (seq-position frames nil
                                              (lambda (fr _) (funcall cut-pred fr)))))
             (frames (seq-take (if cut (seq-take frames cut) frames)
                               elate--max-frames)))
        (vconcat
         (mapcar
          (lambda (fr)
            (let ((args (backtrace-frame-args fr)))
              (list :fun (elate--clip-print (backtrace-frame-fun fr))
                    :args (if (proper-list-p args)
                              (vconcat (mapcar #'elate--clip-print
                                               (seq-take args elate--max-frame-args)))
                            :null))))
          frames)))
    (error :null)))

;;;; RPC functions

(defun elate--rpc-ping ()
  "Liveness probe: answers as long as the command loop services the server."
  (list :pong t))

(defun elate--rpc-emacs-info ()
  "Version, pid, and system type, for session registration."
  (list :version emacs-version
        :pid (emacs-pid)
        :system-type (symbol-name system-type)))

(defvar elate--max-window-text 32768
  "Cap on the visible-text payload of a single window in `state'.
A normal TTY window is a few KiB; very long truncated lines could
otherwise balloon the snapshot (window-end spans the whole logical
line, not just the visible columns).  `elate--rpc-state' rebinds this
downward when many windows share `elate--state-text-budget'.")

(defconst elate--state-text-budget 131072
  "Total visible-text budget across all windows of one `state' snapshot.
emacsclient's print path moves roughly 50 KB/s; without a global
budget, N windows x 32 KiB of truncated long lines would push a single
snapshot toward the controller's RPC timeout (measured: 5 windows =
160 KB = 3.8 s).")

(defun elate--shown-as (display text)
  "What Emacs shows for TEXT with DISPLAY as its `display' property.
TEXT itself, unless DISPLAY replaces it."
  (cond ((stringp display) (substring-no-properties display))
        ((memq (car-safe display) '(left-fringe right-fringe)) "")
        ((eq (car-safe (car-safe display)) 'margin) "")
        (t text)))

(defun elate--string-shown (string)
  "STRING as Emacs displays it, without properties."
  (let ((pos 0) (out nil))
    (while (< pos (length string))
      (let* ((display (get-text-property pos 'display string))
             (hidden (invisible-p (get-text-property pos 'invisible string)))
             (next (min (next-single-char-property-change pos 'display string)
                        (next-single-char-property-change pos 'invisible
                                                          string))))
        (unless hidden
          (push (elate--shown-as display
                                 (substring-no-properties string pos next))
                out))
        (setq pos next)))
    (apply #'concat (nreverse out))))

(defun elate--overlay-strings (pos win)
  "The overlay strings WIN displays at POS, as one string.
In the order of redisplay (`load_overlay_strings' in xdisp.c): first the
after-strings, the highest priority leading, then the before-strings, the
highest priority last.  An overlay that hides its text shows both strings
where it ends."
  (let ((befores nil) (afters nil))
    (dolist (ov (overlays-in (max (point-min) (1- pos))
                             (min (point-max) (1+ pos))))
      (let* ((only (overlay-get ov 'window))
             (priority (overlay-get ov 'priority))
             (priority (if (integerp priority) priority 0))
             (both (invisible-p (overlay-get ov 'invisible)))
             (start (= (overlay-start ov) pos))
             (end (= (overlay-end ov) pos))
             (before (and (or start (and end both))
                          (overlay-get ov 'before-string)))
             (after (and (or end (and start both))
                         (overlay-get ov 'after-string))))
        (unless (and (windowp only) (not (eq only win)))
          (cond ((stringp before)
                 (push (cons priority
                             (concat (elate--string-shown before)
                                     (and (stringp after)
                                          (elate--string-shown after))))
                       befores))
                ((stringp after)
                 (push (cons priority (elate--string-shown after))
                       afters))))))
    (mapconcat #'cdr
               (append (sort afters (lambda (a b) (> (car a) (car b))))
                       (sort befores (lambda (a b) (< (car a) (car b)))))
               "")))

(defun elate--displayed-text (win beg end)
  "The text WIN displays between BEG and END of its (current) buffer.
Includes overlay strings and `display' strings, leaves out invisible
text (\"...\" for an ellipsis), and stops soon after
`elate--max-window-text' characters."
  (let* ((pos beg) (size 0) (out nil)
         (add (lambda (text)
                (push text out)
                (setq size (+ size (length text)))))
         ;; Where each text property changes next.  Searching again at every
         ;; overlay would take time quadratic in the size of the text.
         (changes (list (cons 'display beg) (cons 'invisible beg)))
         (next-change
          (lambda (from)
            (let ((next (min (next-overlay-change from) end)))
              (dolist (change changes next)
                (when (<= (cdr change) from)
                  (setcdr change (next-single-property-change
                                  from (car change) nil end)))
                (setq next (min next (cdr change))))))))
    (while (and (< pos end) (<= size elate--max-window-text))
      (pcase-let* ((`(,invisible . ,hider)
                    (get-char-property-and-overlay pos 'invisible win))
                   (`(,display . ,replacer)
                    (get-char-property-and-overlay pos 'display win))
                   (replacement (elate--shown-as display nil))
                   (hidden (and (not replacement) (invisible-p invisible)))
                   (next (funcall next-change pos)))
        ;; Where an overlay hides the text, the strings come after it.
        (unless (and hidden hider)
          (funcall add (elate--overlay-strings pos win)))
        (cond
         (hidden
          (let (more)
            (while (and (< next end)
                        (setq more (invisible-p (get-char-property
                                                 next 'invisible win))))
              (unless (eq more t) (setq hidden more)) ; an ellipsis
              (setq next (funcall next-change next))))
          (unless (eq hidden t) (funcall add "...")))
         (replacement
          (while (and (< next end)
                      (eq display (get-char-property next 'display win)))
            (setq next (funcall next-change next)))
          (when replacer
            (setq next (max next (min end (overlay-end replacer)))))
          (funcall add replacement))
         (t (funcall add (buffer-substring-no-properties pos next))))
        (setq pos next)))
    ;; Strings at a window's end belong to the line below it.
    (when (and (= pos end) (= end (point-max)))
      (funcall add (elate--overlay-strings end win)))
    (apply #'concat (nreverse out))))

(defun elate--cut-text (text)
  "TEXT cut to `elate--max-window-text' characters, with a marker."
  (if (> (length text) elate--max-window-text)
      (concat (substring text 0 elate--max-window-text) "...[truncated]")
    text))

(defun elate--window-text (win)
  "The text WIN displays, as (START END TEXT).
TEXT can be longer than `elate--max-window-text'."
  (with-current-buffer (window-buffer win)
    ;; Clamp to buffer bounds: window-start can be stale (no redisplay yet
    ;; after the buffer shrank).
    (let* ((start (min (max (window-start win) (point-min)) (point-max)))
           (end (min (max (or (window-end win t) start) start) (point-max))))
      (list start end (elate--displayed-text win start end)))))

(defun elate--window-info (win)
  "Plist describing window WIN: buffer, geometry, point, mode line, visible text."
  (let ((buf (window-buffer win)))
    (with-current-buffer buf
      (save-excursion
        (pcase-let* ((wp (window-point win))
                     (`(,start ,end ,text) (elate--window-text win))
                     (truncated (> (length text) elate--max-window-text)))
          (goto-char wp)
          (list :buffer (buffer-name)
                :selected (elate--jbool (eq win (selected-window)))
                :width (window-total-width win)
                :height (window-total-height win)
                :line (line-number-at-pos wp t)
                :column (current-column)
                :start-line (line-number-at-pos start t)
                :end-line (line-number-at-pos end t)
                :mode-line (substring-no-properties
                            (format-mode-line mode-line-format nil win))
                :text (if truncated
                          (substring text 0 elate--max-window-text)
                        text)
                :text-truncated (elate--jbool truncated)))))))

(defun elate--rpc-screen ()
  "The text of the windows on the screen, the selected window last.
These are the windows of the selected frame, or the top-level frame it
belongs to, with its visible child frames; the minibuffer window too
while it is active."
  (let* ((top (selected-frame))
         (frames nil)
         (windows nil))
    (while (frame-parent top) (setq top (frame-parent top)))
    (dolist (frame (frame-list))
      (when (and (not (eq frame top)) (eq (frame-visible-p frame) t)
                 (frame-ancestor-p top frame))
        (push frame frames)))
    (dolist (frame (cons top frames))
      (dolist (win (window-list frame nil (frame-first-window frame)))
        (push win windows)))
    (setq windows (nreverse windows))
    (when (memq (selected-window) windows)
      (setq windows (append (delq (selected-window) windows)
                            (list (selected-window)))))
    (let ((elate--max-window-text
           (max 4096 (min elate--max-window-text
                          (/ elate--state-text-budget (length windows))))))
      (list :windows
            (vconcat
             (mapcar (lambda (win)
                       (list :buffer (buffer-name (window-buffer win))
                             :text (elate--cut-text
                                    (nth 2 (elate--window-text win)))))
                     windows))))))

(defun elate--layout-node (node)
  "Recursively render NODE of `window-tree' as a plist.
Leaves are window plists; internal nodes carry :split
\(\"vertical\" = windows stacked top-to-bottom, \"horizontal\" =
side by side) and a :children vector."
  (if (windowp node)
      (elate--window-info node)
    (list :split (if (car node) "vertical" "horizontal")
          :children (vconcat (mapcar #'elate--layout-node (cddr node))))))

(defun elate--messages-tail (n)
  "Last N lines of *Messages*."
  (with-current-buffer (messages-buffer)
    (save-restriction
      (widen)
      (save-excursion
        (goto-char (point-max))
        (forward-line (- n))
        (buffer-substring-no-properties (point) (point-max))))))

(defconst elate--max-token-bufs 500
  "Cap on buffers recorded in a `state --since' token.
Bounds token size; sessions with more buffers lose per-buffer change
detection past the cap (rare -- most sessions have far fewer).")

(defun elate--messages-since (pos)
  "New *Messages* text since POS (a char position) as (TEXT . END).
END is the current widened `point-max'; a POS outside the buffer (e.g.
after `message-log-max' truncation) resets to the beginning."
  (with-current-buffer (messages-buffer)
    (save-restriction
      (widen)
      (let* ((max (point-max))
             (start (if (and (numberp pos) (>= pos (point-min)) (<= pos max))
                        pos (point-min))))
        (cons (buffer-substring-no-properties start max) max)))))

(defun elate--state-snapshot ()
  "Cheap monotonic change signals -- the contents of a state token.
A plist of per-buffer `buffer-chars-modified-tick', point, selected
buffer, *Messages* end, and minibuffer depth/prompt; cheap to recompute
and to diff against a decoded token."
  (let ((bufs (make-hash-table :test 'equal :size 128))
        (cur (elate--current-buffer))
        (n 0))
    (catch 'cap
      (dolist (b (buffer-list))
        (let ((name (buffer-name b)))
          ;; Skip internal " *...*" buffers (mutated by Emacs machinery
          ;; such as code-conversion on every RPC -> spurious "modified")
          ;; and *Messages* (tracked via the dedicated messages tail).
          (unless (or (= (length name) 0)
                      (eq (aref name 0) ?\s)
                      (equal name "*Messages*"))
            (when (>= n elate--max-token-bufs) (throw 'cap nil))
            (puthash name (buffer-chars-modified-tick b) bufs)
            (setq n (1+ n))))))
    (let ((mb (active-minibuffer-window)))
      (list :v 1
            :ep (emacs-pid)
            :sel (buffer-name cur)
            :point (with-current-buffer cur (point))
            :ctick (buffer-chars-modified-tick cur)
            :msg (with-current-buffer (messages-buffer)
                   (save-restriction (widen) (point-max)))
            :mb (if mb
                    (list :depth (minibuffer-depth)
                          :prompt (with-current-buffer (window-buffer mb)
                                    (or (minibuffer-prompt) :null)))
                  (list :depth 0 :prompt :null))
            :bufs bufs))))

(defun elate--mint-token (snap)
  "Encode SNAP (an `elate--state-snapshot' plist) as an opaque token."
  (base64-encode-string
   (encode-coding-string (json-serialize snap) 'utf-8) t))

(defun elate--decode-token (s)
  "Decode token S to a hash-table, or nil when undecodable / wrong version.
Hash-table (string keys) keeps buffer-name lookups straightforward --
`json-parse-string' interns alist/plist keys as symbols, which would
mangle buffer names like \"*scratch*\"."
  (condition-case nil
      (let ((obj (json-parse-string
                  (decode-coding-string (base64-decode-string s) 'utf-8)
                  :object-type 'hash-table :array-type 'list
                  :null-object nil :false-object nil)))
        (and (hash-table-p obj) (equal (gethash "v" obj) 1) obj))
    (error nil)))

(defun elate--state-delta (base snap)
  "Delta plist of what changed between decoded BASE and fresh SNAP.
BASE is the `elate--decode-token' hash-table; SNAP an `elate--state-snapshot'.
Always carries :changed; the other keys appear only when non-empty so a
caller pays for what moved.  Point/current-buffer changes are reported
only while the selected buffer is unchanged (a switch shows as
:selection instead)."
  (let ((base-bufs (gethash "bufs" base))    ; hash name -> tick
        (cur-bufs (plist-get snap :bufs))       ; hash name -> tick
        (added '()) (removed '()) (modified '())
        (out '()) (changed nil))
    (maphash
     (lambda (name tick)
       (let ((bt (gethash name base-bufs 'absent)))
         (cond ((eq bt 'absent) (push name added))
               ((not (equal bt tick)) (push name modified)))))
     cur-bufs)
    (maphash
     (lambda (name _tick)
       (when (eq (gethash name cur-bufs 'absent) 'absent)
         (push name removed)))
     base-bufs)
    (let ((b (append
              (and added (list :added (vconcat (nreverse added))))
              (and removed (list :removed (vconcat (nreverse removed))))
              (and modified (list :modified (vconcat (nreverse modified)))))))
      (when b (setq changed t out (nconc out (list :buffers b)))))
    (let* ((cur-sel (plist-get snap :sel))
           (base-sel (gethash "sel" base))
           (same (equal cur-sel base-sel))
           (cur-point (plist-get snap :point))
           (base-point (gethash "point" base))
           (cur-ctick (plist-get snap :ctick))
           (base-ctick (gethash "ctick" base))
           (cur '()))
      (unless same
        (setq changed t
              out (nconc out (list :selection
                                   (list :buffer (list :from base-sel
                                                       :to cur-sel))))))
      (when (and same (not (equal cur-point base-point)))
        (setq cur (nconc cur
                         (with-current-buffer (elate--current-buffer)
                           (save-excursion
                             (goto-char (min cur-point (point-max)))
                             (list :point (list :from base-point :to cur-point
                                                :line (line-number-at-pos (point) t)
                                                :column (current-column))))))))
      (when (and same (not (equal cur-ctick base-ctick)))
        (setq cur (nconc cur (list :modified t))))
      (when cur
        (setq changed t
              out (nconc out (list :current (cons :buffer (cons cur-sel cur)))))))
    (let ((md (elate--messages-since (gethash "msg" base))))
      (when (> (length (car md)) 0)
        (setq changed t out (nconc out (list :messages (car md))))))
    (let* ((cur-mb (plist-get snap :mb))
           (base-mb (gethash "mb" base))
           (cur-depth (or (plist-get cur-mb :depth) 0))
           (base-depth (or (and base-mb (gethash "depth" base-mb)) 0))
           (cur-prompt (let ((p (plist-get cur-mb :prompt)))
                         (if (eq p :null) nil p)))
           (base-prompt (and base-mb (gethash "prompt" base-mb)))
           (mbchg (cond ((and (= base-depth 0) (> cur-depth 0)) "opened")
                        ((and (> base-depth 0) (= cur-depth 0)) "closed")
                        ((and (> cur-depth 0)
                              (not (equal cur-prompt base-prompt)))
                         "prompt-changed"))))
      (when mbchg
        (setq changed t
              out (nconc out
                         (list :minibuffer
                               (append (list :change mbchg)
                                       (and (> cur-depth 0)
                                            (list :prompt (or cur-prompt :null)
                                                  :depth cur-depth))))))))
    (cons :changed (cons (elate--jbool changed) out))))

(defun elate--shown-buffers ()
  "The buffers shown in a window on any frame (minibuffers excluded)."
  (delete-dups (mapcar #'window-buffer (window-list-1 nil 'no-minibuf t))))

(defvar elate--seen-window-buffers (elate--shown-buffers)
  "Buffers shown in windows at the last baseline-moving `state' call.
Seeded when the agent loads, before the session's --load/--eval forms
run, so a window they pop up is news to the first `state'.")

(defconst elate--alert-buffers '("*Warnings*" "*Backtrace*")
  "Buffers whose window appearing means something went wrong.")

(defun elate--layout-news (&optional peek)
  "Plist :windows-appeared (buffers newly shown since the last `state'
call on this session, across frames) and :alerts (visible
`elate--alert-buffers').  Moves the baseline unless PEEK, so each
user-facing call reports what appeared since the one before -- a
*Warnings* split from a missing lexical-binding cookie, a *Backtrace* --
instead of silently changing every later measurement; internal
snapshots (error reports, wait polling, script assertions) peek.  A
window closed and reopened between two calls is not news (the buffer
is still in the baseline); buffers are tracked as objects, so renaming
one is not news either."
  (let* ((cur (elate--shown-buffers))
         (appeared (seq-remove (lambda (b) (memq b elate--seen-window-buffers))
                               cur))
         (names (lambda (bufs) (vconcat (mapcar #'buffer-name bufs)))))
    (unless peek
      (setq elate--seen-window-buffers cur))
    (list :windows-appeared (funcall names appeared)
          :alerts (funcall names
                           (seq-filter (lambda (b)
                                         (member (buffer-name b)
                                                 elate--alert-buffers))
                                       cur)))))

(defun elate--rpc-state (&optional since peek)
  "Full scene snapshot, or a delta when SINCE (a prior token) is given.
Both forms carry a fresh :token and a :mode (\"full\" or \"delta\").  An
undecodable token, or one minted by a since-restarted Emacs, degrades to
a full snapshot tagged with :since-status (\"unknown\"/\"stale-session\")
plus a fresh token, so the caller is never left without usable state.
Both forms always carry :recursion-depth and :in-debugger (see
`elate--debug-state') -- a session parked in the Lisp debugger must be
visible in every snapshot, delta or not.  Full snapshots always carry
:windows-appeared and :alerts (see `elate--layout-news'); a delta
carries them when non-empty.  PEEK leaves the windows-appeared baseline
alone: internal snapshots pass it, only the user-facing `state' moves it."
  (let* ((snap (elate--state-snapshot))
         (token (elate--mint-token snap))
         (news (elate--layout-news peek)))
    (append
     (elate--debug-state)
     (if (not since)
         (append (elate--state-full) news (list :mode "full" :token token))
       (let ((base (elate--decode-token since)))
         (cond
          ((null base)
           (append (elate--state-full) news
                   (list :mode "full" :since-status "unknown" :token token)))
          ((not (equal (gethash "ep" base) (emacs-pid)))
           (append (elate--state-full) news
                   (list :mode "full" :since-status "stale-session" :token token)))
          (t (let ((delta (elate--state-delta base snap)))
               ;; A window appearing is a change even when no buffer did
               ;; (an existing buffer shown anew); alerts ride along only
               ;; while present, like every other delta key.
               (when (> (length (plist-get news :windows-appeared)) 0)
                 (plist-put delta :changed t)
                 (setq delta (append delta
                                     (list :windows-appeared
                                           (plist-get news :windows-appeared)))))
               (when (> (length (plist-get news :alerts)) 0)
                 (setq delta (append delta
                                     (list :alerts (plist-get news :alerts)))))
               (append delta (list :mode "delta" :token token))))))))))

(defun elate--state-full ()
  "One-call snapshot of the full interactive scene.
Everything an outside driver needs for situational awareness: the
current buffer and its modes/point/region/narrowing, the window layout
tree with per-window visible text and mode lines, echo area, active
minibuffer (prompt, input, completion candidates), pending input, last
command, and a *Messages* tail."
  (let* ((buf (elate--current-buffer))
         (idle (current-idle-time))
         ;; Split the snapshot's total text budget across windows so a
         ;; many-window frame of long-line buffers cannot push the payload
         ;; past what the emacsclient pipe moves within the RPC timeout.
         (elate--max-window-text
          (max 4096 (min elate--max-window-text
                         (/ elate--state-text-budget
                            (max 1 (length (window-list nil 'no-minibuf))))))))
    (with-current-buffer buf
      (append
       (when elate--clean-installed
         (list :clean-install
               (list :package-user-dir
                     (elate--jnull (and (boundp 'package-user-dir)
                                        package-user-dir))
                     :packages (vconcat
                                (mapcar (lambda (p) (plist-get p :name))
                                        (reverse elate--clean-installed))))))
       (list :buffer (buffer-name)
            :file (elate--jnull (buffer-file-name))
            :point (point)
            :line (line-number-at-pos (point) t)
            :column (current-column)
            :buffer-size (buffer-size)
            :modified (elate--jbool (buffer-modified-p))
            :narrowed (elate--jbool (buffer-narrowed-p))
            :mark (elate--jnull (mark t))
            :region (if (region-active-p)
                        (list :start (region-beginning)
                              :end (region-end)
                              :size (- (region-end) (region-beginning)))
                      :null)
            :major-mode (symbol-name major-mode)
            :minor-modes (elate--active-minor-modes buf)
            :echo (elate--jnull (current-message))
            :minibuffer (elate--minibuffer-info)
            :minibuffer-depth (minibuffer-depth)
            :input-pending (elate--jbool (input-pending-p))
            :unread (length unread-command-events)
            ;; Clipped: last-command can be an anonymous closure (e.g.
            ;; transient suffixes), whose raw printout is multi-KB and
            ;; would bloat every later snapshot.
            :last-command (if last-command (elate--clip-print last-command) :null)
            :idle (if idle (float-time idle) :null)
            :popups (vconcat (mapcar (lambda (p) (plist-get p :kind))
                                     (elate--popups nil)))
            :windows (elate--layout-node (car (window-tree)))
            :messages-tail (elate--messages-tail 10))))))

(defun elate--rpc-buffer (&optional name from to props)
  "Contents of buffer NAME (default: current), lines FROM..TO (1-based, inclusive).
With PROPS non-nil, additionally return run-length-encoded
face/text-property runs and the overlays for the same range (see
`elate--prop-runs' / `elate--overlay-dump'); font-lock is ensured on
the range first so a never-displayed buffer is still fontified."
  (let ((buf (if (and name (stringp name))
                 (or (get-buffer name)
                     (error "elate: no buffer named %S" name))
               (elate--current-buffer))))
    (with-current-buffer buf
      (save-excursion
        (save-restriction
          (widen)
          (let* ((total (line-number-at-pos (point-max) t))
                 (beg (if (and from (numberp from))
                          (progn (goto-char (point-min))
                                 (forward-line (1- from))
                                 (point))
                        (point-min)))
                 (end (if (and to (numberp to))
                          (progn (goto-char (point-min))
                                 (forward-line to)
                                 (point))
                        (point-max)))
                 (lo (min beg end))
                 (hi (max beg end)))
            (append
             (list :name (buffer-name)
                   :text (buffer-substring-no-properties lo hi)
                   :total-lines total)
             (when props
               (when (and font-lock-mode (fboundp 'font-lock-ensure))
                 (ignore-errors (font-lock-ensure lo hi)))
               (append (list :props (elate--prop-runs lo hi))
                       (elate--overlay-dump lo hi))))))))))

(defun elate--rpc-messages (&optional cursor)
  "Tail of *Messages* since CURSOR (a char position); returns new cursor.
A CURSOR beyond the current buffer end (e.g. after truncation) resets
to the beginning."
  (let ((md (elate--messages-since cursor)))
    (list :text (car md) :cursor (cdr md))))

(defconst elate--max-value-len 65536
  "Cap on the printed length of an eval result.
emacsclient's print path moves roughly 50 KB/s, so an uncapped
multi-megabyte value would blow the controller's subprocess timeout and
masquerade as a busy/blocked Emacs.  Truncated results carry
:truncated t and the full :value-length.")

(defun elate--rpc-eval-at (time &rest args)
  "Call `elate--rpc-eval' with ARGS at TIME, a `float-time'.
The reply also has :started, the time at which that happened."
  ;; Timers run until shortly before TIME.  Not with `sleep-for': macOS can
  ;; wake an idle Emacs in the background 100 ms late.  Nor with
  ;; `accept-process-output': it does not return while output keeps coming.
  (while (< (float-time) (- time 0.05))
    (input-pending-p t))
  (while (< (float-time) time))
  (let ((started (float-time)))
    (append (apply #'elate--rpc-eval args) (list :started started))))

(defun elate--rpc-eval (form-b64 &optional timeout want-frames buffer
                                 json-result)
  "Evaluate the elisp source decoded from FORM-B64.
Returns printed value (truncated at `elate--max-value-len'), *Messages*
delta, and error + backtrace on failure.  TIMEOUT (seconds) arms a
`with-timeout' guard; note that it can only fire if the evaluated code
reaches a timer-servicing point.  With WANT-FRAMES, the error reply also
carries structured :frames (function + printed args per backtrace frame)
captured from the same live stack as the rendered :backtrace string.
The form evaluates in BUFFER (a name) when given, else in the selected
window's buffer -- so `current-buffer', point, and line functions see
what a user looking at the frame would, not an arbitrary RPC-time buffer.
With JSON-RESULT, the value is returned as real JSON (see
`elate--json-value'; :value-encoding \"json\") when it has a faithful
JSON shape and fits the size cap, else as the printed representation
\(:value-encoding \"printed\") -- check the flag, never guess."
  (let* ((src (elate--decode-string form-b64))
         (form (read (concat "(progn\n" src "\n)")))
         (msg-start (with-current-buffer (messages-buffer)
                      (save-restriction (widen) (point-max))))
         (backtrace nil)
         (frames :null)
         (raw nil)
         (got nil)
         (jval nil)
         (json-ok nil)
         (jlen 0)
         (value nil)
         (errstr nil))
    (letrec ((cut-pred
              (lambda (fr)
                (let ((fun (backtrace-frame-fun fr)))
                  (or (eq fun 'elate--rpc-eval)
                      (and (eq fun 'eval)
                           (equal (backtrace-frame-args fr)
                                  (list form t)))))))
             (capture
              (lambda (&rest _args)
                (elate--rearm-debugger)
                (unless backtrace
                  (setq backtrace (elate--backtrace-string capture cut-pred))
                  (when want-frames
                    (setq frames (elate--backtrace-frames capture cut-pred)))))))
      (let ((debugger capture))
        (condition-case err
          (setq raw (with-current-buffer (elate--resolve-buffer buffer)
                      (if (and (numberp timeout) (> timeout 0))
                          (with-timeout (timeout (error "elate: eval timed out after %gs" timeout))
                            (eval form t))
                        (eval form t)))
                got t)
          ((debug error) (setq errstr (error-message-string err))))))
    (when (and got json-result)
      ;; The whole value converts or none of it does: a lossy partial
      ;; conversion would silently reintroduce string surgery downstream.
      (condition-case nil
          (let* ((elate--json-nodes-left 100000)
                 (cand (elate--json-value raw 0)))
            ;; Serializing the wrapped candidate both measures it against
            ;; the size cap and proves json-serialize really accepts it;
            ;; the {"v":...} wrapper adds exactly 6 characters.
            (setq jlen (- (length (json-serialize (list :v cand))) 6))
            (if (> jlen elate--max-value-len)
                (signal 'elate-unjsonable (list "too large"))
              (setq jval cand json-ok t)))
        (error nil)))                   ; fall back to the printed path
    (when (and got (not json-ok))
      ;; Printing itself can signal (a print-method error); capture it as
      ;; an eval error rather than letting a raw RPC error escape.
      (condition-case perr
          (setq value (let ((print-length 4096)
                            (print-level 64))
                        (prin1-to-string raw)))
        (error (setq errstr (format "elate: cannot print the value: %s"
                                    (error-message-string perr))))))
    (let* ((vlen (if value (length value) 0))
           (truncated (> vlen elate--max-value-len)))
      (list :value (cond (json-ok jval)
                         (truncated (substring value 0 elate--max-value-len))
                         (t (elate--jnull value)))
            :value-encoding (if json-ok "json" "printed")
            :truncated (elate--jbool truncated)
            :value-length (if json-ok jlen vlen)
            :error (elate--jnull errstr)
            :backtrace (elate--jnull backtrace)
            :frames frames
            :messages (with-current-buffer (messages-buffer)
                        (save-restriction
                          (widen)
                          (buffer-substring-no-properties
                           (min msg-start (point-max)) (point-max))))))))

(defun elate--rpc-and-parts (form-b64 &optional timeout buffer)
  "Evaluate the parts of the `and' form in FORM-B64 up to the first nil one.
Returns :parts, a vector of :form and :value strings; it is empty when
the source is not a single `and' form.  A part that signals or times out
ends the list with that as its value.  TIMEOUT and BUFFER are as in
`elate--rpc-eval'."
  (let* ((forms (read (concat "(" (elate--decode-string form-b64) "\n)")))
         (form (car forms))
         (parts nil)
         (add (lambda (part value)
                (push (list :form (elate--short-print part) :value value)
                      parts))))
    (when (and (eq (car-safe form) 'and) (null (cdr forms)))
      (with-current-buffer (elate--resolve-buffer buffer)
        (let ((left (cdr form))
              (go t))
          (with-timeout ((or timeout 4)
                         (funcall add (car left) "(timed out)"))
            (while (and go left)
              (funcall add (car left)
                       (condition-case err
                           (let ((value (eval (car left) t)))
                             (setq go value)
                             (elate--short-print value))
                         (error (setq go nil)
                                (concat "error: " (error-message-string err)))))
              (setq left (cdr left)))))))
    (list :parts (vconcat (nreverse parts)))))

(defun elate--short-print (object)
  "OBJECT printed on one line, cut to 200 characters."
  (let* ((print-escape-newlines t)
         (print-length 50)
         (print-level 8)
         (text (prin1-to-string object)))
    (if (> (length text) 200) (concat (substring text 0 199) "…") text)))

(defun elate--macro-abort-report (err keys)
  "Re-signal ERR from a `execute-kbd-macro' of KEYS with the culprit named.
A command that rings the bell terminates the whole macro at C level
\(`bitch_at_user'), and the default message names neither the command nor
where it stopped.  When that is what happened, surface `this-command',
the keys read for it, the buffer, and point; otherwise propagate ERR
unchanged."
  (let ((msg (error-message-string err)))
    (if (string-match-p "ringing the bell" msg)
        (error (concat "elate: key delivery aborted -- %s rang the bell "
                       "in %s at point %d (keys read: %s); the rest of %S "
                       "did not run. Retry with --no-abort-on-bell or --raw.")
               (if this-command (format "%S" this-command) "a command")
               (buffer-name)
               (point)
               (key-description (this-command-keys-vector))
               keys)
      (signal (car err) (cdr err)))))

(defun elate--run-keys (vec)
  "Run the key vector VEC with `execute-kbd-macro'.
At the end of a macro Emacs answers a prompt that is still open, as if
the user had pressed RET.  Cancel a prompt that VEC opened instead, and
signal an error."
  (let* ((depth (minibuffer-depth))
         (prompt nil)
         (exit (lambda ()
                 ;; The command loop clears `real-this-command' before it
                 ;; reads a key, so no command has left the minibuffer.
                 (when (and (null real-this-command)
                            (null prompt)
                            (eq executing-kbd-macro vec)
                            (> (minibuffer-depth) depth))
                   (setq prompt (or (minibuffer-prompt) ""))
                   (throw 'elate--keys-ended nil)))))
    (add-hook 'minibuffer-exit-hook exit 100)
    (catch 'elate--keys-ended
      (unwind-protect
          (execute-kbd-macro vec)
        (remove-hook 'minibuffer-exit-hook exit)))
    (when prompt
      (error (concat "elate: the input ended at the prompt %S, which was "
                     "cancelled. Send the answer too (at least RET), or use "
                     "events delivery (CLI: --events) to leave the prompt "
                     "open")
             (substring-no-properties prompt)))))

(defun elate--rpc-keys (keys &optional method)
  "Deliver KEYS (an Emacs kbd string) semantically.
METHOD is \"macro\" (default; `elate--run-keys', synchronous) or
\"events\" (append to `unread-command-events'; asynchronous, processed
when control returns to the command loop -- use this for sequences that
leave a prompt open, or that may ring the bell: events delivery is not a
macro, so a bell merely beeps instead of aborting the sequence).
The reply's :command is what KEYS resolves to (via `key-binding') in the
selected window's buffer, so a caller can tell a key that ran from one a
buffer keymap swallowed.  :null for an unbound key or a multi-command
sequence (no single binding)."
  (let* ((vec (kbd keys))
         ;; Resolve before delivery (a macro may change the selection), in
         ;; the buffer the keys act in -- not this server buffer.
         (command (elate--binding-name
                   (with-current-buffer (window-buffer (selected-window))
                     (ignore-errors (key-binding vec t))))))
    (pcase (or method "macro")
      ("events"
       (setq unread-command-events
             (nconc unread-command-events
                    (listify-key-sequence vec)))
       (list :delivered "events" :keys keys :command command))
      ("macro"
       (condition-case err
           (progn (elate--run-keys vec)
                  (list :delivered "macro" :keys keys :command command))
         (error (elate--macro-abort-report err keys))))
      (other (error "elate: unknown key delivery method %S" other)))))

(defun elate--rpc-type (text-b64)
  "Queue the text decoded from TEXT-B64 (base64 UTF-8) like typing it.
The GUI replacement for raw tmux typing: the text goes onto
`unread-command-events', so each character runs through the command
loop (auto-indent, minibuffer submission, ...), but unlike raw
terminal bytes this needs a responsive Emacs.  Newlines are delivered
as RET (?\\r), matching what a keyboard sends."
  (let ((keys (listify-key-sequence
               (subst-char-in-string ?\n ?\r
                                     (elate--decode-string text-b64)))))
    (setq unread-command-events (nconc unread-command-events keys))
    (list :queued (length keys) :delivered "events")))

(defun elate--rpc-resize (cols rows)
  "Live-resize the selected GUI frame to COLS x ROWS characters."
  (unless (display-graphic-p)
    (error "elate: agent-side resize is GUI-only; TTY sessions resize through tmux"))
  (set-frame-size (selected-frame) cols rows)
  ;; The window system applies the resize asynchronously, and a tiling WM
  ;; may re-assert its own size right after; wait briefly so the reported
  ;; size is the settled one (and an override is visible to the caller).
  (sit-for 0.6)
  (list :width (frame-width) :height (frame-height)))

(defun elate--rpc-frame-size ()
  "Settled character size of the selected frame.
Read-only; lets elate notice a window manager that resized a GUI
frame out from under the size it asked for.  A managing WM resizes
the window asynchronously, so wait briefly for it to land before
reporting."
  (sit-for 0.6)
  (list :width (frame-width) :height (frame-height)))

(defun elate--rpc-frame-parameter (name)
  "Value of frame parameter NAME on the selected frame, printed.
Used e.g. to resolve the X11 window id (outer-window-id) for
screenshots."
  (let ((value (frame-parameter nil (intern name))))
    (list :name name :value (if value (format "%s" value) :null))))

(defun elate--window-id-int (frame param)
  "Frame PARAM of FRAME as an integer window-system id, or :null.
X11 reports window ids as decimal strings; JSON consumers get ints."
  (let ((v (frame-parameter frame param)))
    (cond ((integerp v) v)
          ((and (stringp v) (string-match-p "\\`[0-9]+\\'" v))
           (string-to-number v))
          (t :null))))

(defun elate--window-geometry (win graphic)
  "Geometry plist for WIN: absolute pixel edges (GUI) or cell edges (TTY)."
  (list :buffer (buffer-name (window-buffer win))
        :selected (elate--jbool (eq win (selected-window)))
        :edges (vconcat (if graphic
                            (window-absolute-pixel-edges win)
                          (window-edges win)))
        :body-edges (vconcat (if graphic
                                 (window-absolute-body-pixel-edges win)
                               (window-edges win t)))))

(defun elate--redisplay (full)
  "Redisplay the selected frame, redrawing all of it first if FULL.
Return what each of its windows shows, as (START HSCROLL VSCROLL)."
  (unless (eq (frame-visible-p (selected-frame)) t)
    (error "The frame is iconified or invisible, so Emacs does not draw it"))
  (when full (redraw-frame))
  (redisplay t)
  (vconcat (mapcar (lambda (w)
                     (vector (window-start w) (window-hscroll w)
                             (window-vscroll w t)))
                   (window-list nil 'no-mini))))

(defun elate--rpc-redraw-step (full)
  "Redisplay the selected frame, completely if FULL."
  (list :starts (elate--redisplay full)))

(defun elate--rpc-redraw (first second redrawn)
  "Capture the frame after two redisplays and after a complete redraw.
FIRST, SECOND and REDRAWN are the PNG files to write.  :captured is
false, and there is no redisplay, if `gpu-capture-frame' does not exist
or cannot capture this frame."
  (if (not (and (fboundp 'gpu-capture-frame) (gpu-capture-frame first)))
      (list :captured :false)
    (let (starts)
      (dolist (file (list first second redrawn))
        (push (elate--redisplay (equal file redrawn)) starts)
        (unless (gpu-capture-frame file)
          (error "`gpu-capture-frame' wrote no picture")))
      (list :captured t :starts (vconcat (nreverse starts))))))

(defun elate--rpc-blink-cursor (on)
  "Turn cursor blinking ON or off; report what it :was."
  (prog1 (list :was (elate--jbool (bound-and-true-p blink-cursor-mode)))
    (blink-cursor-mode (if on 1 -1))))

(defun elate--rpc-window-info ()
  "Per-frame window-system ids and pixel geometry, selected frame first.
Complements `state': `state' carries buffer content and character-cell
sizes, this carries the window-system-level numbers an external client
needs (X11 window ids as ints, absolute pixel edges, char cell size for
line/col to pixel math).  On a TTY frame edges are character cells
\(:units \"chars\") and the ids are :null."
  (let ((frames (cons (selected-frame)
                      (delq (selected-frame) (frame-list)))))
    (list :frames
          (vconcat
           (mapcar
            (lambda (f)
              (let ((graphic (display-graphic-p f))
                    (ws (window-system f)))
                (list :name (elate--jnull (frame-parameter f 'name))
                      :selected (elate--jbool (eq f (selected-frame)))
                      :graphic (elate--jbool graphic)
                      :window-system (if ws (symbol-name ws) :null)
                      :units (if graphic "pixels" "chars")
                      :outer-window-id (elate--window-id-int f 'outer-window-id)
                      :window-id (elate--window-id-int f 'window-id)
                      :outer-edges (vconcat (frame-edges f 'outer-edges))
                      :native-edges (vconcat (frame-edges f 'native-edges))
                      :char-width (frame-char-width f)
                      :char-height (frame-char-height f)
                      :windows (vconcat
                                (mapcar (lambda (w)
                                          (elate--window-geometry w graphic))
                                        (window-list f))))))
            frames)))))


(defun elate--eval-defun (path name)
  "Evaluate the top-level definition of NAME in the file at PATH.
The last `(def... NAME' form whose head is a definer (a macro or
special form: defun, defmacro, defvar, defcustom, cl-defmethod,
define-minor-mode, cl-defstruct, ...; the last wins as under `load',
so a forward `(defvar NAME)' does not shadow the real definition) is
read with the Lisp reader and evaluated in the current buffer under the
file's lexical-binding cookie, with `load-file-name' bound to PATH.
Returns a plist (:name :type :line :lexical) describing what ran.
Loads nothing else from the file: the point is swapping one definition
in or out, e.g. the version from another git revision."
  (let ((sym (intern name)) found lexical)
    (with-temp-buffer
      (insert-file-contents path)
      (delay-mode-hooks (emacs-lisp-mode))
      (let ((enable-local-variables :safe))
        (hack-local-variables))
      (setq lexical lexical-binding)
      (goto-char (point-min))
      (let ((re (concat "^(\\(?:cl-\\)?def[a-z-]*[ \t\n]+"
                        (regexp-quote name) "\\_>")))
        (while (re-search-forward re nil t)
          (let* ((start (match-beginning 0))
                 (form (condition-case err
                           (progn (goto-char start) (read (current-buffer)))
                         (error
                          (error "elate: cannot read the definition at %s:%d: %s"
                                 path (line-number-at-pos start)
                                 (error-message-string err)))))
                 (head (car-safe form))
                 (what (car-safe (cdr-safe form))))
            (if (and (symbolp head) (or (macrop head) (special-form-p head))
                     (or (eq what sym) (eq (car-safe what) sym)))
                (setq found (cons form (line-number-at-pos start)))
              (goto-char (match-end 0)))))))
    (unless found
      (error "elate: no top-level definition of %s in %s" name path))
    (let ((load-file-name path))
      (eval (car found) lexical))
    (list :name name :type (symbol-name (car (car found)))
          :line (cdr found)
          :lexical (and lexical t))))

(defun elate--rpc-lines (&optional bufname)
  "Display geometry of every screen line in the window showing BUFNAME.
BUFNAME nil means the selected window.  Each line: :index (0-based
screen row; rows a multi-line display string owns have no buffer start
and are skipped), :start / :end (buffer positions; the line covers
start..end, end being where the next screen line starts, so a wrapped
buffer line yields several entries), :line (absolute buffer line
number of :start, ignoring narrowing), :y (top edge relative to the
text area, below any tab/header line -- the frame of `mouse' x/y;
negative when vscroll hides part of the first row), :height (visible
pixel height), :clipped-top / :clipped-bottom (pixels hidden above /
below the window) and :partial.  Window fields: :start / :end
\(window-start, window-end), :vscroll (pixels), :hscroll (columns),
:body-width / :body-height (text area pixels), :text-area (frame pixel
edges), the char cell size and the tab/header/mode line heights.  On a
TTY frame a pixel is a character cell (:units \"chars\").  Everything
reflects the last redisplay, like `window-line-height' itself: :lines
is empty when the window has not been redisplayed since its buffer
changed."
  (let* ((win (elate--mouse-window bufname (selected-window)))
         (frame (window-frame win))
         (start (window-start win))
         (end (window-end win))
         ;; `window-line-height' y is window-relative; the text area
         ;; (where `mouse' x/y live) starts below the tab/header lines.
         (yoff (+ (window-tab-line-height win) (window-header-line-height win)))
         (rows nil))
    (with-current-buffer (window-buffer win)
      (save-excursion
        (goto-char start)
        (let ((vpos 0) (done nil))
          (while (not done)
            (let* ((pos (point))
                   (wlh (window-line-height vpos win))
                   (vis (pos-visible-in-window-p pos win t)))
              ;; `window-line-height' clamps a row index past the last
              ;; displayed row to that row instead of returning nil; the
              ;; visibility of the row's start position is the reliable
              ;; stop (a partially visible bottom row still counts).
              (if (or (null wlh) (null vis))
                  (setq done t)
                (let ((moved (vertical-motion 1 win))
                      (top (or (and vis (nth 2 vis)) 0))
                      (bottom (nth 3 wlh)))
                  (push (list :index vpos
                              :start pos :end (point)
                              :line (line-number-at-pos pos t)
                              :y (- (nth 2 wlh) yoff) :height (nth 0 wlh)
                              :clipped-top top :clipped-bottom bottom
                              :partial (elate--jbool (or (> top 0)
                                                         (> bottom 0))))
                        rows)
                  ;; A multi-line display string spans several rows in
                  ;; one motion; follow the rows actually crossed.
                  (setq vpos (+ vpos (max moved 1)))
                  (when (or (zerop moved) (<= (point) pos) (> (point) end))
                    (setq done t)))))))))
    (list :buffer (buffer-name (window-buffer win))
          :units (if (display-graphic-p frame) "pixels" "chars")
          :start start :end end
          :vscroll (window-vscroll win t)
          :hscroll (window-hscroll win)
          :body-width (window-body-width win t)
          :body-height (window-body-height win t)
          :text-area (vconcat (window-inside-pixel-edges win))
          :char-width (frame-char-width frame)
          :char-height (frame-char-height frame)
          :tab-line-height (window-tab-line-height win)
          :header-line-height (window-header-line-height win)
          :mode-line-height (window-mode-line-height win)
          :lines (vconcat (nreverse rows)))))

;;;; Mouse synthesis
;;
;; Mouse events are synthesized inside Emacs: build a real posn at the
;; target (posn-at-point / posn-at-x-y) and dispatch a complete event
;; sequence through the command loop, so whatever bindings a human
;; click would trigger are triggered here too -- buttons, follow-link,
;; mode-line maps, mwheel.  Works identically for TTY and GUI frames
;; and needs no OS-level permissions.

(defun elate--mouse-resolve-pos (win target)
  "Buffer position in WIN's buffer described by TARGET (an alist).
Line/column targets count within the buffer's accessible (narrowed)
region, 1-based for lines; line 0 behaves like line 1.  Out-of-range
pos/line/col clamp to the nearest valid position."
  (with-current-buffer (window-buffer win)
    (let ((pos (alist-get 'pos target))
          (line (alist-get 'line target))
          (col (alist-get 'col target)))
      (cond
       (pos (max (point-min) (min pos (point-max))))
       (line (save-excursion
               (goto-char (point-min))
               (forward-line (1- line))
               (when col (move-to-column col))
               (point)))
       (t (window-point win))))))

(defun elate--seed-mouse-event-kinds ()
  "Give the synthesized mouse event symbols the `event-kind' the C layer sets.
Emacs puts `event-kind' on mouse-N (and its down-/drag-/double- variants)
only when it generates the first real event of that kind, so a sandboxed
Emacs that never saw a real click has none.  `read-key-sequence' keys the
mode-line/fringe prefix expansion and the switch to the clicked buffer's
keymaps on that property: without it a synthesized mode-line click
dispatches as a plain `mouse-1' looked up in the current buffer."
  (dolist (button '(1 2 3))
    (dolist (mod '("" "down-" "up-" "drag-"
                   "double-" "double-down-" "double-drag-"))
      (let ((sym (intern (format "%smouse-%d" mod button))))
        (unless (get sym 'event-kind)
          (put sym 'event-kind 'mouse-click)))))
  (dolist (sym '(wheel-up wheel-down))
    (unless (get sym 'event-kind)
      (put sym 'event-kind 'mouse-click))))

(elate--seed-mouse-event-kinds)

(defconst elate--mouse-areas
  '(("mode-line" . mode-line) ("header-line" . header-line)
    ("tab-line" . tab-line) ("left-fringe" . left-fringe)
    ("right-fringe" . right-fringe) ("left-margin" . left-margin)
    ("right-margin" . right-margin))
  "Mouse target part names and the `posn-area' symbol each resolves to.")

(defun elate--mouse-window (bufname default)
  "The window showing buffer BUFNAME (on any frame), or DEFAULT when nil."
  (if bufname
      (or (get-buffer-window bufname t)
          (error (concat "elate: buffer %S is not displayed in any window; "
                         "show it first, e.g. eval (pop-to-buffer %S)")
                 bufname bufname))
    default))

(defun elate--text-posn (win target)
  "The `posn-at-point' posn in WIN at TARGET's buffer location."
  (let* ((pos (elate--mouse-resolve-pos win target))
         (posn (posn-at-point pos win)))
    (unless posn
      (error (concat "elate: position %d is not visible in window %s; "
                     "scroll it into view first, e.g. eval "
                     "(with-selected-window (get-buffer-window %S) "
                     "(goto-char %d) (recenter))")
             pos win (buffer-name (window-buffer win)) pos))
    posn))

(defun elate--text-xy (win target)
  "Frame pixel (X . Y) of the glyph top-left at TARGET's location in WIN.
A text-area posn's x/y are relative to the window's text area."
  (let ((inside (window-inside-pixel-edges win))
        (xy (posn-x-y (elate--text-posn win target))))
    (cons (+ (nth 0 inside) (car xy)) (+ (nth 1 inside) (cdr xy)))))

(defun elate--scan-area (frame area fixed from to horizontal)
  "First frame pixel (X . Y) whose posn lies in AREA, scanning FROM..TO.
The scanned coordinate is x when HORIZONTAL, else y; FIXED is the other
one.  Nil when no probe hits AREA."
  (let ((step (if (<= from to) 1 -1)) (v from) found)
    (while (and (not found) (if (> step 0) (<= v to) (>= v to)))
      (let* ((xy (if horizontal (cons v fixed) (cons fixed v)))
             (posn (posn-at-x-y (car xy) (cdr xy) frame t)))
        (if (and posn (eq (posn-area posn) area))
            (setq found xy)
          (setq v (+ v step)))))
    found))

(defun elate--line-filler-x (frame xy left step)
  "XY moved left, by STEP pixels at a time, off constructs with a keymap.
A mode/header/tab line construct carrying a `local-map' or `keymap'
text property runs that map instead of the global [AREA mouse-N]
binding; the rightmost spot without one (filler on a stock mode line)
is where \"click the mode line\" means the global binding.  Falls back
to XY when every column down to LEFT has a map (a narrow window whose
mode line is all constructs)."
  (let ((x (car xy)) (y (cdr xy)) (found nil))
    (while (and (not found) (>= x left))
      (let* ((str (posn-string (posn-at-x-y x y frame t))))
        (if (and (consp str) (stringp (car str))
                 (or (get-text-property (cdr str) 'local-map (car str))
                     (get-text-property (cdr str) 'keymap (car str))))
            (setq x (- x step))
          (setq found (cons x y)))))
    (or found xy)))

(defun elate--area-xy (win part target)
  "Frame pixel (X . Y) inside window part PART of WIN, per TARGET.
Mode/header/tab line: the column is TARGET's col (character offset
from the window's left edge; default: the rightmost column whose
construct has no keymap of its own, see `elate--line-filler-x').  Fringes/margins:
the row is that of TARGET's buffer location (pos, or line + col;
default: window-point).  Errors when WIN has no such part."
  (let* ((frame (window-frame win))
         (area (cdr (assoc part elate--mouse-areas)))
         (edges (window-pixel-edges win))
         (left (nth 0 edges)) (top (nth 1 edges))
         (right (1- (nth 2 edges))) (bottom (1- (nth 3 edges)))
         ;; The rightmost char cell of a non-rightmost window's mode line
         ;; is the vertical-line grab zone, not the mode line.
         (line-right (- (nth 2 edges) (frame-char-width frame)
                        (window-right-divider-width win)))
         (xy (pcase area
               ((or 'mode-line 'header-line 'tab-line)
                (let* ((col (alist-get 'col target))
                       (x (if col
                              (min (+ left (* col (frame-char-width frame)))
                                   line-right)
                            line-right))
                       (xy (if (eq area 'mode-line)
                               (elate--scan-area frame area x bottom top nil)
                             (elate--scan-area frame area x top bottom nil))))
                  (if (or col (null xy))
                      xy
                    (elate--line-filler-x frame xy left
                                          (frame-char-width frame)))))
               ((or 'left-fringe 'left-margin)
                (elate--scan-area frame area (cdr (elate--text-xy win target))
                                  left right t))
               ((or 'right-fringe 'right-margin)
                (elate--scan-area frame area (cdr (elate--text-xy win target))
                                  right left t))
               (_ (error "elate: unknown mouse target part %S" part)))))
    (or xy
        (error "elate: window %s (%s) has no %s%s" win
               (buffer-name (window-buffer win)) part
               (pcase area
                 ('mode-line "")
                 ('header-line " (header-line-format is nil)")
                 ('tab-line " (tab-line-format is nil)")
                 ((or 'left-fringe 'right-fringe)
                  " (zero width; TTY frames have none)")
                 (_ " (zero width; see set-window-margins)"))))))

(defun elate--mouse-target (win target)
  "The posn in WIN at the place TARGET describes, consed with its frame xy.
TARGET is an alist: part (\"text\", a name in `elate--mouse-areas', or
\"outside\": a frame posn off every window), a location inside the
part (pos, or line + col; col alone for the mode/header/tab line --
see `elate--area-xy'), or instead x + y, pixels relative to the text
area's top-left (relative to the frame for \"outside\", default (-1 . 0)),
plus dx + dy pixel offsets applied last.  Buffer positions must be
visible in WIN -- scrolling on the caller's behalf would be a side
effect.  The cdr is
the frame pixel (X . Y) the posn was built at, the coordinate system
`posn-at-x-y' takes for interpolating a drag path."
  (let* ((frame (window-frame win))
         (part (or (alist-get 'part target) "text"))
         (x (alist-get 'x target)) (y (alist-get 'y target))
         (dx (or (alist-get 'dx target) 0))
         (dy (or (alist-get 'dy target) 0))
         (plain (and (equal part "text") (not x) (zerop dx) (zerop dy)))
         (xy (cond
              ((equal part "outside") (cons (or x -1) (or y 0)))
              (x (let ((inside (window-inside-pixel-edges win)))
                   (cons (+ (nth 0 inside) x) (+ (nth 1 inside) y))))
              ((equal part "text") (elate--text-xy win target))
              (t (elate--area-xy win part target))))
         (xy (cons (+ (car xy) dx) (+ (cdr xy) dy)))
         (posn (progn
                 (when (or (< (car xy) -1) (< (cdr xy) 0))
                   (error "elate: target (%d, %d) lies left of or above the frame"
                          (car xy) (cdr xy)))
                 (if plain
                     (elate--text-posn win target)
                   (posn-at-x-y (car xy) (cdr xy) frame t)))))
    (when (and (not (equal part "outside")) (not x) (zerop dx) (zerop dy)
               (not (eq (posn-area posn) (cdr (assoc part elate--mouse-areas)))))
      (error "elate: %s target in %s resolved to %s instead" part win
             (or (posn-area posn) "buffer text")))
    (cons posn xy)))

(defun elate--mouse-posn (win target)
  "The posn in WIN at the place TARGET describes (see `elate--mouse-target')."
  (car (elate--mouse-target win target)))

(defun elate--mouse-path (from to steps frame)
  "STEPS posns spread evenly along the straight line FROM -> TO.
FROM and TO are frame-relative pixel (X . Y) conses; the last posn is at
TO itself."
  (let (path)
    (dotimes (i steps)
      (let* ((k (/ (float (1+ i)) steps))
             (x (round (+ (car from) (* k (- (car to) (car from))))))
             (y (round (+ (cdr from) (* k (- (cdr to) (cdr from)))))))
        (push (posn-at-x-y x y frame t) path)))
    (nreverse path)))

(defun elate--mouse-events (action button target to direction count steps)
  "The event sequence implementing ACTION at TARGET, as a list.
TARGET (and, for drag, the destination TO) is an `elate--mouse-target'
cons; BUTTON the mouse button number (1-3).  For drag, STEPS is the
number of `mouse-movement' events emitted along the way, between the
down and the drag event; they are delivered regardless of `track-mouse',
so the down binding's own tracking scope sees them like real motion.
For wheel, DIRECTION is \"up\" or \"down\" and COUNT the number of
notches."
  (let* ((posn (car target))
         (down (intern (format "down-mouse-%d" button)))
         (click (intern (format "mouse-%d" button))))
    (pcase action
      ("click"
       (list (list down posn 1) (list click posn 1)))
      ("double"
       (let ((ddown (intern (format "double-down-mouse-%d" button)))
             (dclick (intern (format "double-mouse-%d" button))))
         (list (list down posn 1) (list click posn 1)
               (list ddown posn 2) (list dclick posn 2))))
      ("drag"
       (append
        (list (list down posn 1))
        (mapcar (lambda (p) (list 'mouse-movement p))
                (elate--mouse-path (cdr target) (cdr to) steps
                                   (window-frame (posn-window posn))))
        (list (list (intern (format "drag-mouse-%d" button))
                    posn (car to)))))
      ("wheel"
       (make-list count
                  (list (if (equal direction "up") 'wheel-up 'wheel-down)
                        posn)))
      (other (error "elate: unknown mouse action %S" other)))))

(defun elate--rpc-mouse (payload-b64)
  "Synthesize the mouse interaction described by PAYLOAD-B64 (base64 JSON).
Payload: {action, button, direction, count, steps, delivery,
target: {buffer, pos, line, col, part, x, y, dx, dy}, to: (same keys)}.
Delivery \"macro\" (default) dispatches synchronously via
`elate--run-keys'; \"events\" queues on `unread-command-events' (use
when the triggered command itself reads input)."
  (let* ((payload (json-parse-string (elate--decode-string payload-b64)
                                     :object-type 'alist
                                     :null-object nil :false-object nil))
         (action (alist-get 'action payload))
         (button (or (alist-get 'button payload) 1))
         (count (or (alist-get 'count payload) 1))
         (steps (or (alist-get 'steps payload) 0))
         (direction (or (alist-get 'direction payload) "down"))
         (delivery (or (alist-get 'delivery payload) "macro"))
         (target (alist-get 'target payload))
         (win (elate--mouse-window (alist-get 'buffer target)
                                   (selected-window)))
         (resolved (elate--mouse-target win target))
         (posn (car resolved))
         (to (alist-get 'to payload))
         (to-resolved (when (equal action "drag")
                        (elate--mouse-target
                         (elate--mouse-window (alist-get 'buffer to) win) to)))
         (events (elate--mouse-events action button resolved to-resolved
                                      direction count steps)))
    (pcase delivery
      ("events"
       (setq unread-command-events
             (nconc unread-command-events (copy-sequence events))))
      ("macro"
       (condition-case err
           (elate--run-keys (vconcat events))
         (user-error
          ;; `undefined' (an unbound key) dings, and a ding aborts the
          ;; macro with this generic message; say where the click went.
          (if (string-match-p "ringing the bell" (error-message-string err))
              (error (concat "elate: Emacs rang the bell dispatching %s "
                             "mouse-%d at %s in %s%s -- an unbound key "
                             "there (e.g. [%smouse-%d]) or a command that "
                             "dinged")
                     action button
                     (or (posn-area posn) (if (windowp (posn-window posn))
                                              "buffer text" "no window"))
                     (if (windowp (posn-window posn))
                         (buffer-name (window-buffer (posn-window posn)))
                       "the frame")
                     (if to-resolved
                         (format " (drag end: %s)"
                                 (plist-get (elate--posn-summary to-resolved)
                                            :area))
                       "")
                     (if (posn-area posn) (format "%s " (posn-area posn)) "")
                     button)
            (signal (car err) (cdr err))))))
      (other (error "elate: unknown mouse delivery %S" other)))
    (append
     (list :action action
           :button button
           :events (length events)
           :delivered delivery)
     (elate--posn-summary resolved)
     (when to-resolved
       (list :to (elate--posn-summary to-resolved))))))

(defun elate--posn-summary (resolved)
  "Result plist for RESOLVED (an `elate--mouse-target' cons).
:area is the posn's area, \"outside\" for a frame posn off every window,
or null for buffer text; :x/:y are frame pixels (cells on a TTY)."
  (let* ((posn (car resolved)) (w (posn-window posn)))
    (list :buffer (if (windowp w) (buffer-name (window-buffer w)) :null)
          :area (cond ((not (windowp w)) "outside")
                      ((posn-area posn) (format "%s" (posn-area posn)))
                      (t :null))
          :pos (elate--jnull (and (windowp w) (posn-point posn)))
          :x (car (cdr resolved))
          :y (cdr (cdr resolved)))))

;;;; System pointer (warp / query)
;;
;; Unlike `mouse' above, which synthesizes events through the command
;; loop, these move and read the REAL window-system pointer.  Code
;; dispatched from `special-event-map' (drag-and-drop ClientMessages,
;; XdndDrop in particular carries no coordinates) reads the live pointer
;; position below the command loop, so only a real warp can target it.

(defun elate--pointer-query ()
  "Root-absolute pointer position, resolved to a buffer location if ours.
When the pointer sits over one of this Emacs's frames, :buffer/:pos/
:line/:col name the spot under it (:area for non-text parts like the
mode line); over foreign windows or the root they are :null.  Frames
are matched by edge containment in `frame-list' order, not stacking
order: a foreign window covering the frame is invisible here."
  (let* ((pp (mouse-absolute-pixel-position))
         (x (car pp)) (y (cdr pp))
         (frame (seq-find
                 (lambda (f)
                   (and (display-graphic-p f)
                        (pcase-let ((`(,l ,top ,r ,b)
                                     (frame-edges f 'outer-edges)))
                          (and (<= l x) (< x r) (<= top y) (< y b)))))
                 (frame-list)))
         (posn (when frame
                 (pcase-let ((`(,nl ,nt ,_r ,_b)
                              (frame-edges frame 'native-edges)))
                   (posn-at-x-y (- x nl) (- y nt) frame t))))
         (base (list :x x :y y
                     :frame (if frame
                                (elate--jnull (frame-parameter frame 'name))
                              :null))))
    (if (and posn (windowp (posn-window posn))
             (null (posn-area posn)) (posn-point posn))
        (let ((win (posn-window posn))
              (pt (posn-point posn)))
          (with-current-buffer (window-buffer win)
            (save-excursion
              (goto-char pt)
              (append base
                      (list :buffer (buffer-name)
                            :pos pt
                            :line (line-number-at-pos pt t)
                            :col (current-column)
                            :area :null)))))
      (append base
              (list :buffer :null :pos :null :line :null :col :null
                    :area (if (and posn (posn-area posn))
                              (format "%s" (posn-area posn))
                            :null))))))

(defun elate--point-on-display-p (x y)
  "Non-nil when root-absolute pixel X,Y lies on one of the monitors."
  (seq-some (lambda (monitor)
              (pcase (alist-get 'geometry monitor)
                (`(,mx ,my ,mw ,mh)
                 (and (<= mx x) (< x (+ mx mw)) (<= my y) (< y (+ my mh))))))
            (display-monitor-attributes-list)))

(defun elate--pointer-warp (payload)
  "Warp the system pointer per PAYLOAD (an alist), then report back.
PAYLOAD carries either root-absolute x + y, or a buffer location
\(buffer, and pos or line + col; buffer defaults to the selected
window's).  Buffer targets land in the middle of the glyph cell so the
point is unambiguously inside it.  The reply is a fresh
`elate--pointer-query'.  A target on no monitor (e.g. a frame a window
manager parked off-screen) signals before warping, and a warp the window
system ignored (macOS declines targets on displays at negative global
coordinates) signals instead of reporting the stale position as
success."
  (let* ((x (alist-get 'x payload))
         (y (alist-get 'y payload))
         (target
          (if (and x y)
              (cons x y)
            (let* ((bufname (alist-get 'buffer payload))
                   (win (if bufname
                            (or (get-buffer-window bufname t)
                                (error (concat "elate: buffer %S is not "
                                               "displayed in any window; show "
                                               "it first, e.g. eval "
                                               "(pop-to-buffer %S)")
                                       bufname bufname))
                          (selected-window)))
                   (frame (window-frame win))
                   (pos (elate--mouse-resolve-pos win payload))
                   (pp (or (window-absolute-pixel-position pos win)
                           (error (concat "elate: position %d is not visible "
                                          "in window %s; scroll it into view "
                                          "first")
                                  pos win))))
              (cons (+ (car pp) (/ (frame-char-width frame) 2))
                    (+ (cdr pp) (/ (frame-char-height frame) 2)))))))
    (unless (elate--point-on-display-p (car target) (cdr target))
      (error (concat "elate: the pointer target (%d, %d) lies on no display "
                     "-- the frame is off-screen (a window manager may have "
                     "moved it; `elate window-info' shows its edges and "
                     "`elate info' the monitors)")
             (car target) (cdr target)))
    ;; Warp, then confirm it took. Retried a few times: a human moving
    ;; the physical mouse overrides a warp instantly, so a transient
    ;; mismatch gets another chance before it is declared a refusal.
    (let ((attempts 3)
          (tol 5)
          (landed nil)
          (ok nil))
      (while (and (not ok) (> attempts 0))
        (set-mouse-absolute-pixel-position (car target) (cdr target))
        (sit-for 0.05)
        (setq landed (mouse-absolute-pixel-position))
        (setq ok (and (<= (abs (- (car landed) (car target))) tol)
                      (<= (abs (- (cdr landed) (cdr target))) tol))
              attempts (1- attempts)))
      (unless ok
        (error (concat "elate: the window system did not move the pointer "
                       "(asked for (%d, %d), it sits at (%d, %d)) -- the "
                       "target may lie on a display macOS refuses to warp "
                       "to (negative global coordinates), or a human is "
                       "moving the physical mouse")
               (car target) (cdr target) (car landed) (cdr landed))))
    (elate--pointer-query)))

(defun elate--rpc-pointer (&optional action payload-b64)
  "Move or read the real window-system pointer.  GUI frames only.
ACTION \"query\" (default): where the pointer is, root-absolute, plus
the buffer/line/col under it when over one of our frames.  ACTION
\"warp\": PAYLOAD-B64 (base64 JSON) targets root-absolute {x,y} or a
buffer location {buffer,pos|line,col}; replies with the post-warp
query so callers get confirmation in one round trip."
  (unless (display-graphic-p)
    (error "elate: pointer is GUI-only; a TTY frame has no system pointer"))
  (pcase (or action "query")
    ("query" (elate--pointer-query))
    ("warp"
     (unless payload-b64
       (error "elate: pointer warp needs a target payload"))
     (elate--pointer-warp
      (json-parse-string (elate--decode-string payload-b64)
                         :object-type 'alist
                         :null-object nil :false-object nil)))
    (other (error "elate: unknown pointer action %S (use warp/query)" other))))

;;;; Focus and ordered-event injection
;;
;; Focus events are window-system events: a real focus change is delivered
;; as the list event (focus-in FRAME) / (focus-out FRAME), bound in
;; `special-event-map' to `handle-focus-in' / `handle-focus-out' (which set
;; the `last-focus-update' frame parameter and run
;; `after-focus-change-function').  We reproduce that by pushing the same
;; list event onto `unread-command-events', so it drains through the command
;; loop and `special-event-map' exactly as the real thing does.
;;
;; Two hard constraints, established empirically, shape this:
;;   * A bare symbol (focus-in) is NOT dispatched; the second element must
;;     be a live frame or `handle-focus-in' skips its body.
;;   * Only the special event at the HEAD of `unread-command-events' fires,
;;     and only if Emacs is waiting for input when it is queued; behind
;;     another event, or while a command runs, it counts as an undefined
;;     key.  The Python side therefore splits a mixed sequence into per-turn
;;     batches (each focus event leading its batch) and waits for that
;;     before each -- one `send-events' RPC delivers one batch.
;;   * `execute-kbd-macro' rings the bell on a focus event (it routes through
;;     normal key lookup, where focus-in is unbound), so there is no
;;     synchronous "macro" delivery for focus: events delivery only.
;;
;; Emacs lets its idle clock run on through focus events (they are in
;; `while-no-input-ignore-events'), and an event queued right behind one does
;; not stop it either: `current-idle-time' would call Emacs idle while that
;; event's command runs.  A focus event with others behind it is therefore
;; queued as (elate-focus EVENT), which stops the clock.

(defun elate--handle-focus (event)
  "Handle the focus event wrapped in EVENT, (elate-focus (focus-in FRAME))."
  (interactive "e")
  (setq last-input-event (cadr event))
  (command-execute (lookup-key special-event-map
                               (vector (car last-input-event)))
                   nil (vector last-input-event) t))

(define-key special-event-map [elate-focus] #'elate--handle-focus)

(defun elate--resolve-frame (name)
  "The frame named NAME (its `name' frame parameter), or the selected frame.
NAME nil selects the current frame; a non-matching NAME errors."
  (if (and name (stringp name))
      (or (seq-find (lambda (f) (equal (frame-parameter f 'name) name))
                    (frame-list))
          (error "elate: no frame named %S" name))
    (selected-frame)))

(defun elate--focus-state-override (&optional frame)
  "Override for `frame-focus-state' deriving focus from `last-focus-update'.
A NON-NATIVE shim: an injected focus event cannot move the C-owned focus
state `frame-focus-state' normally reports, so once this advice is
installed the state is read from the `last-focus-update' frame parameter
that `handle-focus-in' / `handle-focus-out' set (t after focus-in, nil
after focus-out)."
  (and (frame-parameter (or frame (selected-frame)) 'last-focus-update) t))

(defun elate--ensure-focus-state-shim ()
  "Install the `frame-focus-state' shim once (idempotent)."
  (unless (advice-member-p #'elate--focus-state-override 'frame-focus-state)
    (advice-add 'frame-focus-state :override #'elate--focus-state-override)))

(defvar elate--event-last-down nil
  "Posn of the latest down-mouse spec in the `send-events' batch being built.
A drag-mouse spec starts its drag there, as the C layer would.")

(defun elate--event-from-spec (spec win frame)
  "The Emacs event(s) for one decoded SPEC (an alist), as a list.
WIN is the target window for mouse locations; FRAME the frame for focus
events.  Mouse locations reuse `elate--mouse-posn' (a nil location means
the window's point).  A key spec expands to several events; the others to
exactly one, so the caller `append's the results into one ordered stream."
  (pcase (alist-get 'type spec)
    ("focus"
     (list (list (intern (concat "focus-" (alist-get 'dir spec))) frame)))
    ("key"
     (listify-key-sequence (kbd (alist-get 'keys spec))))
    ("mouse"
     (let* ((event (alist-get 'event spec))
            (button (or (alist-get 'button spec) 1))
            (posn (elate--mouse-posn win (alist-get 'loc spec))))
       (pcase event
         ((or "wheel-up" "wheel-down" "mouse-movement")
          (list (list (intern event) posn)))
         ("double-mouse"
          (list (list (intern (format "double-mouse-%d" button)) posn 2)))
         ("drag-mouse"
          (unless elate--event-last-down
            (error "elate: drag-mouse-%d needs a down-mouse-%d earlier in the same batch (a focus token starts a new batch)"
                   button button))
          (list (list (intern (format "drag-mouse-%d" button))
                      elate--event-last-down posn)))
         ("down-mouse"
          (setq elate--event-last-down posn)
          (list (list (intern (format "down-mouse-%d" button)) posn 1)))
         (_ (list (list (intern (format "%s-%d" event button)) posn 1))))))
    (other (error "elate: unknown event spec type %S" other))))

(defun elate--rpc-send-events (payload-b64)
  "Queue one ordered batch of events described by PAYLOAD-B64 (base64 JSON).
Payload: {events:[spec...], buffer, frame, set_focus_state}.  Each spec is
{type:\"focus\"|\"mouse\"|\"key\", ...} (see `elate--event-from-spec').  The
built events are appended to `unread-command-events' in order, draining
through the command loop on the next turn; observe the effect with `wait'
/ `state'.  Focus injection sets the `last-focus-update' frame parameter
and runs `after-focus-change-function'; with set_focus_state, it also
installs the (non-native) `frame-focus-state' shim."
  (let* ((payload (json-parse-string (elate--decode-string payload-b64)
                                     :object-type 'alist
                                     :null-object nil :false-object nil))
         (specs (append (alist-get 'events payload) nil))
         (bufname (alist-get 'buffer payload))
         (frame (elate--resolve-frame (alist-get 'frame payload)))
         (win (if bufname
                  (or (get-buffer-window bufname)
                      (error (concat "elate: buffer %S is not displayed in "
                                     "any window; show it first, e.g. eval "
                                     "(pop-to-buffer %S)")
                             bufname bufname))
                (selected-window)))
         (elate--event-last-down nil)
         (events (apply #'append
                        (mapcar (lambda (s) (elate--event-from-spec s win frame))
                                specs))))
    (when (alist-get 'set_focus_state payload)
      (elate--ensure-focus-state-shim))
    (when (and (cdr events)
               (memq (car-safe (car events)) '(focus-in focus-out)))
      (setcar events (list 'elate-focus (car events))))
    (setq unread-command-events
          (nconc unread-command-events (copy-sequence events)))
    (list :queued (length events)
          :specs (length specs)
          :buffer (buffer-name (window-buffer win))
          :frame (elate--jnull (frame-parameter frame 'name))
          :focus-state-shim (elate--jbool
                             (alist-get 'set_focus_state payload))
          :delivered "events")))

(defun elate--rpc-echo ()
  "Echo area and active minibuffer only: the cheap targeted read.
A fraction of the cost of `state', which marshals every window's
visible text through the (slow) emacsclient print path."
  (list :echo (elate--jnull (current-message))
        :minibuffer (elate--minibuffer-info)))

(defun elate--debug-state ()
  "Recursive-edit / Lisp-debugger visibility fields.
The semantic channel keeps answering while Emacs sits in the debugger's
recursive edit (server process filters still run there), so probes must
carry these fields explicitly or an outside driver concludes \"idle\"
while everything it sends is landing in a stuck recursive edit.
:recursion-depth is the raw `recursion-depth' (minibuffers count -- an
active minibuffer is legitimate waiting, compare `minibuffer-depth');
:in-debugger is t while a `debugger-mode' *Backtrace* buffer is up
inside a recursive edit."
  (let* ((depth (recursion-depth))
         (bt (get-buffer "*Backtrace*"))
         (in-debugger (and bt (> depth 0)
                           (with-current-buffer bt
                             (derived-mode-p 'debugger-mode))
                           t)))
    (list :recursion-depth depth
          :in-debugger (elate--jbool in-debugger))))

(defun elate--rpc-debug (&optional action)
  "Inspect or unwind the Lisp debugger / a recursive edit.
ACTION \"show\" (default): the *Backtrace* buffer's text (:null when
there is none) plus the `elate--debug-state' fields.  ACTION \"abort\":
throw to top level -- scheduled on a 0s timer rather than thrown
directly, because this RPC executes inside the server's process filter
and a direct throw would unwind the filter before the reply is written;
the timer fires from the (recursive) command loop right after the reply
goes out.  Exiting the debugger this way also restores the window
configuration it saved on entry.  At recursion depth 0 nothing is
scheduled (:scheduled :false) -- there is nothing to unwind, and a stray
throw would clobber unrelated state (kbd macro, prefix arg, staged
minibuffer).  Poll `state' afterwards to confirm the depth reached 0.
\"abort\" also sets `debug-on-quit' to `elate--debug-on-quit', at any
depth."
  (pcase (or action "show")
    ("show"
     (let ((bt (get-buffer "*Backtrace*")))
       (append (elate--debug-state)
               (list :backtrace
                     (if (buffer-live-p bt)
                         (with-current-buffer bt
                           (elate--clip-string
                            (buffer-substring-no-properties (point-min)
                                                            (point-max))
                            elate--max-value-len))
                       :null)))))
    ("abort"
     (set-default-toplevel-value 'debug-on-quit elate--debug-on-quit)
     ;; At depth 0 there is nothing to unwind, and a stray top-level throw
     ;; is not free: it would abort an in-progress kbd macro, drop a
     ;; prefix arg, or close a deliberately staged minibuffer prompt.
     (if (> (recursion-depth) 0)
         (progn (run-at-time 0 nil #'top-level)
                (append (elate--debug-state) (list :scheduled t)))
       (append (elate--debug-state) (list :scheduled :false))))
    (other (error "elate: unknown debug action %S (use show/abort)" other))))

(defun elate--rpc-idle ()
  "Idle/busy probe.
:idle is seconds since the last command-loop activity (a large value is
healthy -- Emacs is waiting for input, not wedged).  Also carries the
`elate--debug-state' fields: an Emacs parked in the Lisp debugger looks
perfectly idle by every other measure here.  For \"did the buffer
output settle?\" use the `buffer-tick' probe / `wait stable' instead."
  (let ((idle (current-idle-time)))
    (append
     (list :idle (if idle (float-time idle) :null)
           :input-pending (elate--jbool (input-pending-p))
           :unread (length unread-command-events)
           :minibuffer-active (elate--jbool (active-minibuffer-window)))
     (elate--debug-state))))

(defun elate--rpc-buffer-tick (&optional name)
  "Modification tick of buffer NAME (default: current), for output-settled waits.
Returns :exists, :tick (`buffer-chars-modified-tick' -- bumped by every
text change, process-filter output included), and :live-process (whether
the buffer has a running process).  A missing buffer reports
:exists :false so a waiter can poll until it appears."
  (let ((buf (if (and name (stringp name))
                 (get-buffer name)
               (elate--current-buffer))))
    (if (not (buffer-live-p buf))
        (list :exists :false :name (and (stringp name) name))
      (with-current-buffer buf
        (let ((proc (get-buffer-process buf)))
          (list :exists t
                :name (buffer-name)
                :tick (buffer-chars-modified-tick)
                :live-process (elate--jbool
                               (and proc (process-live-p proc)))))))))

(defun elate--buffer-processes (buf)
  "Live processes whose `process-buffer' is BUF, in `process-list' order."
  (let (procs)
    (dolist (p (process-list) (nreverse procs))
      (when (and (eq (process-buffer p) buf) (process-live-p p))
        (push p procs)))))

(defun elate--resolve-target-process (name process)
  "The process to send input to: (PROC . BUFFER-OR-NIL).
PROCESS (a process name) wins when given: it is looked up globally, and
when NAME is also given the process must belong to that buffer (catches
targeting typos).  Without PROCESS, buffer NAME (default: current) must
have exactly ONE live process -- zero or several is an error naming the
candidates, never a silent pick."
  (if process
      (let ((proc (get-process process))
            (buf (and name (elate--resolve-buffer name))))
        (unless (and proc (process-live-p proc))
          (error "elate: no live process named %S (live: %s)" process
                 (mapconcat #'process-name
                            (seq-filter #'process-live-p (process-list))
                            ", ")))
        (when (and buf (not (eq (process-buffer proc) buf)))
          (error "elate: process %S belongs to buffer %S, not %S"
                 process
                 (and (process-buffer proc) (buffer-name (process-buffer proc)))
                 (buffer-name buf)))
        (cons proc (process-buffer proc)))
    (let* ((buf (elate--resolve-buffer name))
           (procs (elate--buffer-processes buf)))
      (cond
       ((null procs)
        (error "elate: buffer %S has no live process" (buffer-name buf)))
       ((cdr procs)
        (error (concat "elate: buffer %S has %d live processes (%s); "
                       "pick one explicitly with the process argument "
                       "(--process). NOTE: none of them may be the write "
                       "path the package actually uses -- a package can "
                       "write to a raw fd or its own channel; if input "
                       "seems to vanish, call its send function via eval")
               (buffer-name buf) (length procs)
               (mapconcat #'process-name procs ", ")))
       (t (cons (car procs) buf))))))

(defun elate--send-to-process (name payload &optional process)
  "Send string PAYLOAD to the subprocess of buffer NAME; report it.
NAME defaults to the current buffer; PROCESS (a process name) targets a
process explicitly instead (see `elate--resolve-target-process' for the
selection rule).  Errors rather than silently picking among several
candidates or writing to nothing."
  (pcase-let* ((`(,proc . ,buf) (elate--resolve-target-process name process)))
    (process-send-string proc payload)
    (list :process (process-name proc)
          :buffer (if buf (buffer-name buf) :null)
          :command (let ((cmd (process-command proc)))
                     (if (consp cmd) (mapconcat #'identity cmd " ") :null))
          :bytes (string-bytes payload))))

(defun elate--rpc-send-process (&optional name text-b64 as-kbd process)
  "Send input to the subprocess of buffer NAME (default: current).
TEXT-B64 is base64 UTF-8.  With AS-KBD non-nil it is an Emacs kbd
string, so \"C-c\" sends ^C (SIGINT to a shell's foreground job),
\"RET\" sends a newline, etc.  PROCESS names a process to target
explicitly (needed when the buffer has several).  This is the
comint/REPL/terminal companion to keys: it talks to the process, not
the command loop."
  (let ((payload (if text-b64 (elate--decode-string text-b64) "")))
    (when as-kbd
      (setq payload (concat (kbd payload))))
    (elate--send-to-process name payload process)))

(defun elate--rpc-send-process-file (path &optional name process)
  "Send the contents of PATH to the subprocess of buffer NAME.
For payloads too large for the argv limit -- PATH is read inside Emacs
rather than carried through emacsclient's command line.  PROCESS as in
`elate--rpc-send-process'."
  (elate--send-to-process
   name (with-temp-buffer (insert-file-contents path) (buffer-string))
   process))

;;;; describe

(defun elate--definition-file (sym type)
  "File defining SYM (TYPE as for `find-lisp-object-file-name'), or nil."
  (condition-case nil
      (let ((file (find-lisp-object-file-name sym type)))
        (cond ((eq file 'C-source) "C source code")
              ((stringp file) file)))
    (error nil)))

(defun elate--doc-string (sym)
  "Docstring of function SYM, or nil."
  (ignore-errors (documentation sym)))

(defun elate--obsolete-info (sym prop)
  "Obsolescence plist for SYM read from PROP, or :null when current.
PROP is `byte-obsolete-info' (functions) or `byte-obsolete-variable'."
  (let ((obs (get sym prop)))
    (if (not obs)
        :null
      (list :use (if (car obs) (format "%s" (car obs)) :null)
            :since (let ((when- (car (last obs))))
                     (if when- (format "%s" when-) :null))))))

(defun elate--function-info (sym)
  "Structured description of function SYM (which may be undefined)."
  (let* ((defined (fboundp sym))
         (autoloaded (and defined (autoloadp (symbol-function sym))))
         ;; For a not-yet-loaded autoload, `help-function-arglist' returns
         ;; an explanatory *string*; report :null + :autoloaded t instead
         ;; of a quoted sentence masquerading as an arglist.
         (arglist (and defined
                       (condition-case nil
                           (help-function-arglist sym t)
                         (error t)))))         ; t = unknown
    (list :name (symbol-name sym)
          :defined (elate--jbool defined)
          :command (elate--jbool (commandp sym))
          :autoloaded (elate--jbool autoloaded)
          :arglist (if (and defined (listp arglist))
                       (format "%S" arglist)
                     :null)
          :obsolete (elate--obsolete-info sym 'byte-obsolete-info)
          :doc (elate--jnull (and defined (elate--doc-string sym)))
          :file (elate--jnull (and defined (elate--definition-file sym 'defun)))
          :keys (vconcat
                 (and defined
                      (ignore-errors
                        (mapcar #'key-description
                                (where-is-internal sym nil nil t))))))))

(defun elate--describe-key (keys)
  "Resolve KEYS (a kbd string) in the current context, like `describe-key'."
  ;; `kbd' is lenient: "C-x C-" parses without error and then merely looks
  ;; unbound, which teaches the caller "unbound" when they actually typo'd
  ;; the notation.  Reject the obvious malformation (a modifier with no
  ;; key) explicitly.
  (dolist (tok (split-string keys "[ \t]+" t))
    (when (string-match-p "\\`\\([ACHMSs]-\\)+\\'" tok)
      (error "elate: malformed key sequence %S: token %S has a modifier but no key"
             keys tok)))
  (with-current-buffer (elate--current-buffer)
    (let* ((vec (kbd keys))
           (binding (key-binding vec t)))
      (append
       (list :key keys
             :bound (elate--jbool binding)
             :prefix (elate--jbool (keymapp binding))
             :binding (elate--binding-name binding))
       ;; Attach the full function description only for a command symbol
       ;; (not a prefix keymap or an anonymous function).
       (and binding (symbolp binding) (not (keymapp binding))
            (list :function (elate--function-info binding)))))))

(defun elate--clip-print (obj)
  "OBJ printed, clipped to a sane length."
  (let ((print-length 50)
        (print-level 6))
    (let ((s (prin1-to-string obj)))
      (if (> (length s) 2000) (concat (substring s 0 2000) "...") s))))

(defun elate--binding-name (binding)
  "Name of resolved key BINDING, for a JSON reply.
:null when nil (unbound or multi-command), \"prefix keymap\" for a
prefix, the symbol name for a command, else a clipped print form."
  (cond
   ((null binding) :null)
   ((keymapp binding) "prefix keymap")
   ((symbolp binding) (symbol-name binding))
   (t (elate--clip-print binding))))

(defun elate--describe-variable (sym)
  "Structured description of variable SYM in the current buffer's context."
  (with-current-buffer (elate--current-buffer)
    (let ((defined (boundp sym)))
      (list :name (symbol-name sym)
            :defined (elate--jbool defined)
            :value (if defined (elate--clip-print (symbol-value sym)) :null)
            :local (elate--jbool (and defined (local-variable-p sym)))
            :custom (elate--jbool (custom-variable-p sym))
            :obsolete (elate--obsolete-info sym 'byte-obsolete-variable)
            :doc (elate--jnull
                  (ignore-errors
                    (documentation-property sym 'variable-documentation)))
            :file (elate--jnull (elate--definition-file sym 'defvar))))))

(defun elate--describe-mode (sym)
  "Structured description of major/minor mode SYM.
:enabled is :null (unknown) for a minor mode whose state variable
cannot be resolved -- never a false \"disabled\"."
  (with-current-buffer (elate--current-buffer)
    (let ((minor (memq sym minor-mode-list)))
      (list :name (symbol-name sym)
            :defined (elate--jbool (fboundp sym))
            :minor (elate--jbool minor)
            :enabled (if (not minor)
                         (elate--jbool (eq major-mode sym))
                       ;; The state variable is usually the mode symbol but
                       ;; may differ (auto-fill-mode -> auto-fill-function).
                       (let ((var (elate--minor-mode-variable sym)))
                         (if (and var (boundp var))
                             (elate--jbool (symbol-value var))
                           :null)))
            :doc (elate--jnull (elate--doc-string sym))
            :file (elate--jnull (elate--definition-file sym 'defun))))))

(defun elate--rpc-describe (kind name)
  "Describe NAME as KIND: \"key\", \"function\", \"variable\", or \"mode\".
Key lookup resolves bindings in the current buffer's context, like
`describe-key'.  Unknown functions/variables/modes return
:defined false rather than an error."
  (pcase kind
    ("key" (elate--describe-key name))
    ((or "function" "variable" "mode")
     (let ((sym (intern-soft name)))
       (if (not sym)
           (list :name name :defined :false)
         (pcase kind
           ("function" (elate--function-info sym))
           ("variable" (elate--describe-variable sym))
           ("mode" (elate--describe-mode sym))))))
    (_ (error "elate: unknown describe kind %S (use key/function/variable/mode)"
              kind))))

;;;; ERT runner

(defconst elate--ert-max-backtrace 4000
  "Cap on a single test's rendered backtrace, in characters.
The whole result set travels through the ~50 KB/s emacsclient print
path; a suite with many failures must not blow the RPC timeout.")

(defconst elate--ert-max-messages 2000
  "Cap on a single test's captured *Messages* output, in characters.")

(defun elate--ert-parse-selector (str)
  "Parse STR into an ERT selector.
Reads STR as elisp: t, keywords (:failed, :new), compound selectors
\((tag NAME), (not ...), (and ...)) and quoted strings pass through.
A bare symbol is used as a test name when such a test exists, and as
a name-matching regexp otherwise (so \"my-pkg-\" works unquoted).
STR must be exactly one readable form: trailing tokens (a typo'd
selector would silently run a *different* set of tests) and reader
errors (an unbalanced \"(tag\") are loud errors, never a silent
fallback -- a regexp that doesn't read as one form must be quoted."
  (let ((str (string-trim str)))
    (if (string-empty-p str)
        t
      (pcase-let ((`(,form . ,end)
                   (condition-case err
                       (read-from-string str)
                     (error
                      (error "elate: unreadable ERT selector %S (%s); quote regexps, e.g. \"^my-pkg-\""
                             str (error-message-string err))))))
        (when (string-match-p "[^ \t\n]" (substring str end))
          (error "elate: ERT selector %S has trailing %S after the first form; quote regexps, e.g. \"^my-pkg-\""
                 str (string-trim (substring str end))))
        (cond ((eq form t) t)
              ((null form) str)
              ((keywordp form) form)
              ((symbolp form) (if (ert-test-boundp form) form str))
              (t form))))))

(defun elate--ert-backtrace-string (frames)
  "Render FRAMES (as stored in an ERT result) like an eval backtrace.
Frames at and below ERT's own test runner are dropped as machinery;
output is clipped at `elate--ert-max-backtrace'."
  (condition-case nil
      (when frames
        (let* ((cut (seq-position
                     frames nil
                     (lambda (fr _)
                       (memq (backtrace-frame-fun fr)
                             '(ert--run-test-internal ert-run-test)))))
               (frames (if cut (seq-take frames cut) frames))
               (print-length 50)
               (print-level 8))
          (elate--clip-string (backtrace-to-string frames)
                              elate--ert-max-backtrace)))
    (error nil)))

(defun elate--ert-status (result)
  "RESULT's status as a string.
ERT represents both `should' failures and signalled errors as
`ert-test-failed'; the condition distinguishes them, so \"failed\" vs
\"error\" is derived from its car."
  (cond ((ert-test-passed-p result) "passed")
        ((ert-test-skipped-p result) "skipped")
        ((ert-test-quit-p result) "quit")
        ((ert-test-aborted-with-non-local-exit-p result) "aborted")
        ((ert-test-failed-p result)
         (if (eq (car-safe (ert-test-result-with-condition-condition result))
                 'ert-test-failed)
             "failed"
           "error"))
        (t "unknown")))

(defun elate--ert-test-entry (test result duration)
  "Structured plist for one finished TEST with RESULT and DURATION."
  (let ((with-cond (ert-test-result-with-condition-p result)))
    (list :name (symbol-name (ert-test-name test))
          :status (elate--ert-status result)
          :expected (elate--jbool (ert-test-result-expected-p test result))
          :duration duration
          :condition (if with-cond
                         (let ((print-length 50)
                               (print-level 8))
                           (elate--clip-string
                            (prin1-to-string
                             (ert-test-result-with-condition-condition result))
                            2000))
                       :null)
          :backtrace (if with-cond
                         (elate--jnull
                          (elate--ert-backtrace-string
                           (ert-test-result-with-condition-backtrace result)))
                       :null)
          :messages (elate--clip-string
                     (or (ert-test-result-messages result) "")
                     elate--ert-max-messages))))

(defun elate--ert-contain-quit (orig info)
  "Run ORIG on INFO; record a quit inside the test body as its result.
Emacs 29 compatibility shim (installed as :around advice on
`ert--run-test-internal' only when `emacs-major-version' < 30).

Emacs 29's ERT catches in-test quits through the `debugger' variable
plus `debug-on-quit', but eval.c's signal_or_quit only consults the
debugger when no enclosing handler matches the signal -- and inside an
elate RPC, server.el's request machinery always provides one, so a
quit (keyboard-quit in a test body, or raw C-g hitting a running test)
sailed past ERT, past `elate-rpc' (whose handler matches `error', not
`quit'), and surfaced as an \"*ERROR*: Quit\" emacsclient reply that
killed the whole run.  Emacs >= 30's ERT catches the signal with
`handler-bind', which runs unconditionally; this advice gives 29 the
same contract: the quit becomes the test's result (status \"quit\",
counted unexpected) and the run continues.

Known, unavoidable difference from 30+: this `condition-case' handler
runs AFTER the stack has unwound, so the recorded result carries
:backtrace nil / :infos nil -- unlike 30's `handler-bind' capture,
which records a real backtrace and `ert-info' context for quits.
Status/expected-p/run-continuation (the actual contract) are
identical; only the per-test backtrace/condition payload is poorer."
  (condition-case err
      (funcall orig info)
    (quit
     (setf (ert--test-execution-info-result info)
           (make-ert-test-quit :condition err :backtrace nil :infos nil))
     nil)))

(when (< emacs-major-version 30)
  (advice-add 'ert--run-test-internal :around #'elate--ert-contain-quit))

(defun elate--rpc-load-file (path)
  "Load the elisp file at PATH into the session.
Used to bring a test file in before an ERT run.  A load error is
reported as a normal RPC error with backtrace."
  (let ((file (expand-file-name path)))
    (unless (file-readable-p file)
      (error "elate: cannot read file %s" file))
    (load file nil t)
    (list :loaded file)))

(defun elate--rpc-ert (selector-b64 &optional timeout)
  "Run ERT tests matching the selector decoded from SELECTOR-B64.
Tests run *interactively* (live redisplay, real window-system state)
inside this session via `ert-run-tests' with a structural listener:
per-test status, duration, captured *Messages* output, and -- for
failures -- condition and trimmed backtrace are read off the result
objects, never scraped from the *ert* buffer.  The INTERACTIVELY
argument of `ert-run-tests' is nil on purpose: its sole effect is a
`y-or-n-p' \"Abort testing?\" prompt after a test whose result is a
`quit' -- inside a synchronous RPC that prompt can never be answered
and would eat the whole timeout budget.  With nil, a quitting test
\(`keyboard-quit' in the body, or raw C-g hitting a running test) is
simply recorded with status \"quit\" and the run moves on.  TIMEOUT
\(seconds) arms a `with-timeout' around the whole run; like eval
timeouts it can only fire while the running test services timers
\(sleep-for, sit-for, accept-process-output) -- a hard elisp loop is
the controller's subprocess timeout's problem.  On timeout the reply
carries the partial results, :timed-out t, and the interrupted
test's name (it also appears in :tests with status \"aborted\")."
  (let* ((selector (elate--ert-parse-selector
                    (elate--decode-string selector-b64)))
         (entries nil)
         (interrupted nil)
         (t0 0.0)
         (run-start (float-time))
         (timed-out nil)
         (listener
          (lambda (event &rest args)
            (pcase event
              ('test-started
               (setq t0 (float-time)))
              ('test-ended
               ;; The with-timeout throw unwinds through ERT's
               ;; unwind-protect, which fires this event with an
               ;; "aborted" result for the interrupted test -- the
               ;; timeout forms themselves run only after the unwind,
               ;; so the interrupted test's name is captured here.
               (when (ert-test-aborted-with-non-local-exit-p (nth 2 args))
                 (setq interrupted (ert-test-name (nth 1 args))))
               (push (elate--ert-test-entry (nth 1 args) (nth 2 args)
                                            (- (float-time) t0))
                     entries))))))
    (unwind-protect
        (catch 'elate--ert-timeout
          (if (and (numberp timeout) (> timeout 0))
              (with-timeout (timeout
                             (setq timed-out t)
                             (throw 'elate--ert-timeout nil))
                (ert-run-tests selector listener nil))
            (ert-run-tests selector listener nil)))
      ;; ERT entered its own debugger for every failing test; re-arm so
      ;; later RPC/eval errors still capture backtraces.
      (elate--rearm-debugger))
    (let* ((tests (nreverse entries))
           (count (lambda (status)
                    (seq-count (lambda (e)
                                 (equal (plist-get e :status) status))
                               tests))))
      (list :selector (let ((print-length 50) (print-level 8))
                        (prin1-to-string selector))
            :total (length tests)
            :passed (funcall count "passed")
            :failed (funcall count "failed")
            :errors (funcall count "error")
            :skipped (funcall count "skipped")
            :unexpected (seq-count (lambda (e)
                                     (eq (plist-get e :expected) :false))
                                   tests)
            :duration (- (float-time) run-start)
            :timed-out (elate--jbool timed-out)
            :interrupted (if (and timed-out interrupted)
                             (symbol-name interrupted)
                           :null)
            :error (if timed-out
                       (format "elate: ERT run timed out after %gs%s"
                               timeout
                               (if interrupted
                                   (format " while running %s" interrupted)
                                 ""))
                     :null)
            :tests (vconcat tests)))))

;;;; Lint: byte-compile + checkdoc

(defun elate--lint-byte-compile (file)
  "Byte-compile FILE; return warning/error item plists.
The .elc goes to <session>/lint/ -- never next to the source, where a
stale .elc on `load-path' would shadow newer sources in later loads --
and is deleted right afterwards; only the log matters.  Items are
parsed from a fresh *Compile-Log*, whose \"file:line:col: Severity:\"
lines are the byte compiler's stable programmatic surface.  All
cleanup (kill the log buffer, delete the .elc) runs in the
`unwind-protect', so an interrupted lint (quit, `with-timeout' firing
mid-compile) leaves no residue in the session."
  (require 'bytecomp)
  (let* ((dest-dir (expand-file-name "lint" elate-session-dir))
         (dest (expand-file-name
                (concat (file-name-nondirectory file) "c") dest-dir))
         (byte-compile-dest-file-function (lambda (_f) dest))
         (byte-compile-verbose nil)
         (log-buf (get-buffer-create byte-compile-log-buffer))
         (items nil))
    (make-directory dest-dir t)
    (unwind-protect
        (progn
          (with-current-buffer log-buf
            (let ((inhibit-read-only t)) (erase-buffer)))
          (let ((inhibit-message t))
            (condition-case err
                (byte-compile-file file)
              (error
               (push (list :file file :tool "byte-compile"
                           :line :null :col :null :severity "error"
                           :message (error-message-string err))
                     items))))
          (with-current-buffer log-buf
            (goto-char (point-min))
            (while (not (eobp))
              (let ((line (buffer-substring-no-properties
                           (line-beginning-position) (line-end-position))))
                (cond
                 ;; :file is always the absolute input path: the log prints
                 ;; whatever name the compiler used (often the bare basename),
                 ;; and a single-file lint owns every entry anyway.
                 ((string-match (concat "\\`\\(.+?\\):\\([0-9]+\\):\\([0-9]+\\):"
                                        " \\(Warning\\|Error\\): \\(.*\\)\\'")
                                line)
                  (push (list :file file
                              :tool "byte-compile"
                              :line (string-to-number (match-string 2 line))
                              :col (string-to-number (match-string 3 line))
                              :severity (downcase (match-string 4 line))
                              :message (match-string 5 line))
                        items))
                 ((string-match "\\`\\(.+?\\): ?\\(Warning\\|Error\\): \\(.*\\)\\'"
                                line)
                  (push (list :file file
                              :tool "byte-compile"
                              :line :null :col :null
                              :severity (downcase (match-string 2 line))
                              :message (match-string 3 line))
                        items))))
              (forward-line 1))))
      (when (buffer-live-p log-buf) (kill-buffer log-buf))
      (when (file-exists-p dest) (delete-file dest)))
    (nreverse items)))

(defun elate--lint-checkdoc (file)
  "Run checkdoc over FILE programmatically; return item plists.
Items are collected via `checkdoc-create-error-function' (positions
resolved to line/column in the visited buffer).  A buffer we had to
create for the visit is killed afterwards so the session's buffer
list stays clean."
  (require 'checkdoc)
  (let* ((items nil)
         (existing (find-buffer-visiting file))
         (checkdoc-autofix-flag 'never)
         (checkdoc-diagnostic-buffer " *elate-checkdoc*")
         (checkdoc-create-error-function
          (lambda (text start _end &optional _unfixable)
            (push (list :file file :tool "checkdoc"
                        :line (if start (line-number-at-pos start t) :null)
                        :col (if start
                                 (save-excursion (goto-char start)
                                                 (current-column))
                               :null)
                        :severity "warning"
                        :message text)
                  items)
            nil)))
    (unwind-protect
        (let ((buf (or existing (find-file-noselect file))))
          (unwind-protect
              (with-current-buffer buf
                (let ((inhibit-message t))
                  (checkdoc-current-buffer t)))
            (unless existing (kill-buffer buf))))
      (when (get-buffer checkdoc-diagnostic-buffer)
        (kill-buffer checkdoc-diagnostic-buffer)))
    (nreverse items)))

(defun elate--package-lint-severity (type)
  "Normalize a package-lint TYPE symbol to the lint severity vocabulary.
package-lint reports `error', `warning', or `info'; the first two map
onto the existing byte-compile/checkdoc severities, and `info' passes
through (a strictly informational finding).  An unknown type degrades
to \"warning\" rather than dropping the finding."
  (pcase type
    ('error "error")
    ('warning "warning")
    ('info "info")
    (_ "warning")))

(defun elate--ensure-package-lint (archive-dir)
  "Make `package-lint' loadable in this session, installing it if needed.
Idempotent: a no-op once `package-lint-buffer' is `fboundp'.  Otherwise
package.el is pointed at a sandbox-local `package-user-dir' (the same
prelude pattern `elate-clean-install' uses), the archives are
configured, `package-archive-contents' is populated, and package-lint
is installed into the sandbox elpa/.

ARCHIVE-DIR, when non-nil, is a local directory holding an
`archive-contents' index.  package.el treats any archive location that
is not an http(s): URL as a plain absolute directory path (it reads the
index with `insert-file-contents-literally'), so the directory is used
directly -- the whole operation is offline and reproducible.  When
ARCHIVE-DIR is nil the standard archives (GNU + nongnu + MELPA) are
configured and `package-refresh-contents' fetches their indexes over
the network (convenient but non-deterministic; cached for the session
by the `fboundp' guard above).

Any failure -- offline, an empty/indexless archive, package-lint not
in the archive -- is signalled as a clear `error'.  It travels back
through `elate-rpc's `condition-case' as the flat {ok:false, error}
shape with a state snapshot, so the semantic channel and the session
survive and every other tool keeps working."
  (unless (fboundp 'package-lint-buffer)
    (require 'package)
    (let ((dir (and archive-dir (expand-file-name archive-dir))))
      (when (and dir (not (file-readable-p
                           (expand-file-name "archive-contents" dir))))
        (error "elate: --archive-dir %s has no readable archive-contents (point it at a directory built as a package archive)"
               (or archive-dir dir)))
      ;; Sandbox-local install, explicit custom-file (Custom would
      ;; otherwise rewrite the generated init.el), nil archives so only
      ;; what we configure below can be reached.
      (setq package-user-dir (expand-file-name "elpa" elate-session-dir)
            package-archives nil
            custom-file (expand-file-name "custom.el" elate-session-dir))
      (if dir
          ;; A bare absolute path, NOT a file:// URL: package.el routes a
          ;; non-http(s) location through `insert-file-contents-literally'
          ;; and rejects "file://..." as "not a url nor an absolute file
          ;; name".
          (setq package-archives (list (cons "elate-local" dir)))
        (setq package-archives
              '(("gnu"    . "https://elpa.gnu.org/packages/")
                ("nongnu" . "https://elpa.nongnu.org/nongnu/")
                ("melpa"  . "https://melpa.org/packages/"))))
      (package-initialize)
      ;; `package-refresh-contents' populates `package-archive-contents'
      ;; (which package-lint's dependency checks read, so it MUST be set
      ;; before `package-lint-buffer' runs).  For a local archive the
      ;; refresh is a pure offline file copy of the on-disk index; for
      ;; the standard archives it fetches over the network.
      (condition-case err
          (let ((inhibit-message t))
            (package-refresh-contents))
        (error
         (error "elate: could not load package archives%s: %s (use --archive-dir for an offline, reproducible run)"
                (if dir (format " from %s" dir) " (network)")
                (error-message-string err))))
      (unless (assq 'package-lint package-archive-contents)
        (error "elate: package-lint is not in the configured archive%s (use --archive-dir pointing at an archive that provides it)"
               (if dir (format " %s" dir) "s")))
      (condition-case err
          (let ((inhibit-message t))
            (package-install 'package-lint))
        (error
         (error "elate: installing package-lint failed: %s (use --archive-dir for an offline, reproducible run)"
                (error-message-string err))))
      (require 'package-lint)
      (unless (fboundp 'package-lint-buffer)
        (error "elate: package-lint installed but package-lint-buffer is unavailable")))))

(defun elate--lint-package-lint (file)
  "Run package-lint over FILE; return item plists tagged :tool \"package-lint\".
`package-lint-buffer' returns (LINE COL TYPE MESSAGE) tuples over a
visited buffer that MUST be in `emacs-lisp-mode'.  Same buffer hygiene
as `elate--lint-checkdoc': an existing visit is reused and left alone;
a buffer we had to create is killed afterwards.  `package-lint-buffer'
reads `package-archive-contents', which `elate--ensure-package-lint'
populates before this runs."
  (let* ((items nil)
         (existing (find-buffer-visiting file)))
    (unwind-protect
        (let ((buf (or existing (find-file-noselect file))))
          (unwind-protect
              (with-current-buffer buf
                ;; package-lint-buffer errors unless the buffer is in
                ;; emacs-lisp-mode; a freshly visited .el already is, but
                ;; enforce it so an existing visit in some other mode (or
                ;; fundamental-mode) does not break the run.
                (unless (derived-mode-p 'emacs-lisp-mode)
                  (delay-mode-hooks (emacs-lisp-mode)))
                (let ((inhibit-message t))
                  (dolist (tuple (package-lint-buffer buf))
                    (let ((line (nth 0 tuple))
                          (col (nth 1 tuple))
                          (type (nth 2 tuple))
                          (msg (nth 3 tuple)))
                      (push (list :file file :tool "package-lint"
                                  :line (if (integerp line) line :null)
                                  :col (if (integerp col) col :null)
                                  :severity (elate--package-lint-severity type)
                                  :message (format "%s" msg))
                            items)))))
            (unless existing (kill-buffer buf))))
      nil)
    (nreverse items)))

(defun elate--lint-file (file &optional package-lint archive-dir)
  "Byte-compile + checkdoc FILE; return the combined item list.
When PACKAGE-LINT is non-nil, package-lint is run additively and its
items (tagged :tool \"package-lint\") are appended.  ARCHIVE-DIR is an
optional local directory holding an `archive-contents' index, used
directly as a package archive (a plain path, not a file:// URL) for
installing package-lint (see `elate--ensure-package-lint').  package-lint
is set up once before
the per-file work; a setup failure aborts the whole lint with a clear
error (the session and channel survive -- it travels as the flat error
shape), rather than silently degrading to bytecomp+checkdoc only."
  (when package-lint
    (elate--ensure-package-lint archive-dir))
  (append (elate--lint-byte-compile file)
          (condition-case err
              (elate--lint-checkdoc file)
            (error
             (list (list :file file :tool "checkdoc"
                         :line :null :col :null
                         :severity "error"
                         :message (error-message-string err)))))
          (when package-lint
            (condition-case err
                (elate--lint-package-lint file)
              (error
               (list (list :file file :tool "package-lint"
                           :line :null :col :null
                           :severity "error"
                           :message (error-message-string err))))))))

(defun elate--rpc-lint (path &optional timeout package-lint archive-dir)
  "Lint the file at PATH: byte-compile + checkdoc, as structured items.
Each item is {file, tool, line, col, severity, message}.  PATH is a
path on purpose: file contents must never travel over the (~1 MiB)
argv transport.  NOTE: byte-compilation runs in THIS session, so the
file's compile-time code (`eval-when-compile', macro expansion,
top-level `require's) is EXECUTED here -- inherent to in-session
linting against the session's load-path.  TIMEOUT (seconds) arms a
`with-timeout' backstop around the lint, same discipline as eval/ert:
it can only fire while the compile-time code services timers; a hard
elisp loop falls to the controller's subprocess timeout.  Cleanup
\(log buffer, .elc, visit buffers) runs in `unwind-protect's, so a
timed-out or quit-interrupted lint leaves no residue.

When PACKAGE-LINT is non-nil, package-lint is run additively (items
tagged :tool \"package-lint\"); ARCHIVE-DIR is an optional local
directory holding an `archive-contents' index, used directly as a
package archive (a plain path, not a file:// URL) to install
package-lint offline and reproducibly (see
`elate--ensure-package-lint').  package-lint setup
runs inside the same `with-timeout', so a wedged network refresh is
bounded too; a setup failure aborts the lint with a clear error and
the channel survives (it travels as the flat {ok:false} error shape)."
  (let ((file (expand-file-name path)))
    (unless (file-readable-p file)
      (error "elate: cannot read file %s" file))
    (list :file file
          :items (vconcat
                  (if (and (numberp timeout) (> timeout 0))
                      (with-timeout (timeout
                                     (error "elate: lint of %s timed out after %gs (likely stuck compile-time code; lint untrusted files in a throwaway session)"
                                            file timeout))
                        (elate--lint-file file package-lint archive-dir))
                    (elate--lint-file file package-lint archive-dir))))))

;;;; Profiler

(defconst elate--profiler-max-functions 30
  "Cap on the number of entries in a profile report's top-function list.")

(defconst elate--profiler-max-tree-nodes 400
  "Total node budget for one rendered profile calltree.
The whole report travels through the ~50 KB/s emacsclient print path;
a deep, bushy calltree must not blow the RPC timeout.")

(defconst elate--profiler-default-depth 6
  "Default depth limit for the rendered profile calltree.")

(defconst elate--profiler-max-depth 20
  "Hard cap on the rendered calltree depth.
`json-serialize' (Emacs 29-31) refuses nesting deeper than ~50
levels, and every calltree level costs two (the node object plus its
children array) on top of the ~4-level reply envelope: depth 20 peaks
at ~44 nested levels, comfortably inside the limit, whereas depth 24+
made `elate--encode' fail on deep-recursion profiles -- exactly the
trees a high depth is wanted for.")

(defun elate--profiler-entry-name (entry)
  "Human-readable name for profiler backtrace/calltree ENTRY.
Mirrors the profiler-report UI's naming: t is the \"Others\" bucket,
`...' is the unified tree's leftover node, symbols print as-is, and
anonymous closures/byte-code objects go through
`help-fns-function-name'."
  (cond ((eq entry t) "Others")
        ((eq entry '\.\.\.) "...")
        ((symbolp entry) (symbol-name entry))
        ((stringp entry) entry)
        (t (or (ignore-errors
                 (substring-no-properties (help-fns-function-name entry)))
               (elate--clip-print entry)))))

(defun elate--profiler-merge-log (old new)
  "Merge profiler log NEW into OLD (hash tables); return the merged log."
  (cond ((null old) new)
        ((null new) old)
        (t (maphash (lambda (k v) (puthash k (+ v (gethash k old 0)) old)) new)
           old)))

(defun elate--profiler-drain ()
  "Move pending live profiler samples into profiler.el's log variables.
Unlike stock `profiler-report' (which replaces the variables, silently
discarding samples retrieved by an earlier report), live samples are
MERGED in, so repeated reports while profiling keep accumulating.

Emacs 29 quirk (profiler.c): `profiler-cpu-log'/`profiler-memory-log'
allocate the replacement log -- a pre-filled Lisp hash table of
profiler-log-size key vectors, ~2-3 MB -- BEFORE detaching the old
one, so reading a log while the *memory* profiler is running records
those megabytes as self-samples (attributed to profiler-memory-log)
into the very log being returned.  Emacs >= 30 stops the profiler
around the export in C (and its replacement log is raw C memory,
invisible to malloc_probe).  Mimic that here: on 29, pause the memory
profiler across the reads.  No samples are lost -- the reads drain
everything collected so far, and sampling resumes right after."
  (let ((pause (and (< emacs-major-version 30)
                    (profiler-memory-running-p))))
    (when pause (profiler-memory-stop))
    ;; unwind-protect: a signal/quit between the stop above and the
    ;; restart (merge error, memory-full, C-g hitting the RPC) must not
    ;; leave the memory profiler silently stopped for the rest of the
    ;; profile window.
    (unwind-protect
        (progn
          (when (and (fboundp 'profiler-cpu-running-p)
                     (profiler-cpu-running-p))
            (setq profiler-cpu-log
                  (elate--profiler-merge-log profiler-cpu-log
                                             (profiler-cpu-log))))
          (when (or pause (profiler-memory-running-p))
            (setq profiler-memory-log
                  (elate--profiler-merge-log profiler-memory-log
                                             (profiler-memory-log)))))
      (when pause (profiler-memory-start)))))

(defun elate--profiler-log-total (log)
  "Sum of all sample counts in LOG."
  (let ((n 0))
    (when log
      (maphash (lambda (_bt count) (setq n (+ n count))) log))
    n))

(defun elate--profiler-percent (count total)
  "COUNT as a percentage of TOTAL, rounded to one decimal."
  (/ (round (* 1000.0 count) (max 1 total)) 10.0))

(defun elate--profiler-top-functions (log total)
  "Aggregate LOG per function; return (:functions VEC :functions-truncated B).
Each entry carries :self (samples with the function on top of the
stack), :total (samples with it anywhere in the backtrace, counted
once per backtrace), and both as percentages of TOTAL.  Sorted by
self count, capped at `elate--profiler-max-functions'."
  (let ((self (make-hash-table :test 'equal))
        (agg (make-hash-table :test 'equal)))
    (maphash
     (lambda (backtrace count)
       (let ((seen (make-hash-table :test 'equal))
             (max (length backtrace)))
         (let ((top (and (> max 0) (aref backtrace 0))))
           (when top
             (let ((name (elate--profiler-entry-name top)))
               (puthash name (+ count (gethash name self 0)) self))))
         (dotimes (i max)
           (let ((f (aref backtrace i)))
             (when f
               (let ((name (elate--profiler-entry-name f)))
                 (unless (gethash name seen)
                   (puthash name t seen)
                   (puthash name (+ count (gethash name agg 0)) agg))))))))
     log)
    (let ((entries nil))
      (maphash
       (lambda (name total-count)
         (let ((self-count (gethash name self 0)))
           (push (list :name name
                       :self self-count
                       :self-percent (elate--profiler-percent self-count total)
                       :total total-count
                       :total-percent (elate--profiler-percent total-count
                                                               total))
                 entries)))
       agg)
      (setq entries (sort entries
                          (lambda (a b)
                            (or (> (plist-get a :self) (plist-get b :self))
                                (and (= (plist-get a :self) (plist-get b :self))
                                     (> (plist-get a :total)
                                        (plist-get b :total)))))))
      (list :functions (vconcat (seq-take entries
                                          elate--profiler-max-functions))
            :functions-truncated
            (elate--jbool (> (length entries)
                             elate--profiler-max-functions))))))

(defun elate--profiler-tree-children (node depth max-depth total budget)
  "Render NODE's children (sorted by count) as a vector of node plists.
DEPTH is the current depth, MAX-DEPTH the limit, TOTAL the profile's
sample total (for percentages), and BUDGET a one-element list holding
the remaining node allowance (mutated).  Children beyond the depth
limit or the budget are dropped; the parent carries
:children-truncated t when that happens."
  (let ((children (sort (copy-sequence (profiler-calltree-children node))
                        #'profiler-calltree-count>))
        (out nil)
        (truncated nil))
    (if (>= depth max-depth)
        (setq truncated (consp children))
      (dolist (child children)
        (if (<= (car budget) 0)
            (setq truncated t)
          (setcar budget (1- (car budget)))
          (let ((sub (elate--profiler-tree-children
                      child (1+ depth) max-depth total budget)))
            (push (list :name (elate--profiler-entry-name
                               (profiler-calltree-entry child))
                        :count (profiler-calltree-count child)
                        :percent (elate--profiler-percent
                                  (profiler-calltree-count child) total)
                        :children (car sub)
                        :children-truncated (cdr sub))
                  out)))))
    (cons (vconcat (nreverse out)) (elate--jbool truncated))))

(defun elate--profiler-section (log units max-depth)
  "Structured report for one profiler LOG: totals, top functions, calltree.
UNITS labels what the counts mean (\"samples\" for cpu, \"bytes\" for
mem).  The calltree is profiler.el's own unified tree
\(`profiler-calltree-build'), depth-limited to MAX-DEPTH and capped at
`elate--profiler-max-tree-nodes' nodes."
  (let* ((total (elate--profiler-log-total log))
         (tree (profiler-calltree-build log))
         (budget (list elate--profiler-max-tree-nodes)))
    (pcase-let ((`(,children . ,truncated)
                 (elate--profiler-tree-children tree 0 max-depth total budget)))
      (append
       (list :units units
             :total total
             :depth max-depth
             :tree children
             :tree-truncated (if (or (eq truncated t) (<= (car budget) 0))
                                 t
                               :false))
       (elate--profiler-top-functions log total)))))

(defun elate--profiler-report (depth)
  "Structured report over the accumulated profiler logs.
Sections :cpu and/or :mem appear for the data that exists; an error is
signalled when there is none.  DEPTH limits the rendered calltree."
  (elate--profiler-drain)
  (unless (or profiler-cpu-log profiler-memory-log)
    (error "elate: no profiler data; run `profile start' (or one-shot `profile run') first"))
  (let ((depth (if (and (numberp depth) (> depth 0))
                   (min (floor depth) elate--profiler-max-depth)
                 elate--profiler-default-depth)))
    (append
     (list :running (elate--jbool (profiler-running-p)))
     (and profiler-cpu-log
          (list :cpu (elate--profiler-section profiler-cpu-log
                                              "samples" depth)))
     (and profiler-memory-log
          (list :mem (elate--profiler-section profiler-memory-log
                                              "bytes" depth))))))

(defun elate--rpc-profiler (action &optional mode depth)
  "Drive Emacs's native profiler: ACTION is start/stop/report.
For \"start\", MODE is \"cpu\" (default), \"mem\", or \"cpu+mem\";
starting resets any previously collected logs and garbage-collects
first (so garbage predating the window is never charged to it); a
profile covers exactly one start..stop window.  \"stop\" drains the
pending samples into profiler.el's log variables and stops the
samplers.  \"report\"
\(optionally depth-limited to DEPTH) renders the accumulated logs --
it works both while profiling and after \"stop\".  NOTE: profiles are
session-history dependent (everything the session ran is in the
samples, including elate's own RPC servicing); profile in a fresh
session for authoritative numbers."
  (pcase action
    ("start"
     (let ((mode (intern (or mode "cpu"))))
       (unless (memq mode '(cpu mem cpu+mem))
         (error "elate: unknown profiler mode %S (use cpu/mem/cpu+mem)" mode))
       (when (profiler-running-p)
         (error "elate: the profiler is already running; `profile stop' (or `profile report') it first"))
       ;; Capability check BEFORE the reset: on a build without the
       ;; SIGPROF profiler a failed cpu start must not destroy the
       ;; previous profile's logs.
       (when (and (memq mode '(cpu cpu+mem))
                  (not (fboundp 'profiler-cpu-start)))
         (error "elate: this Emacs lacks the SIGPROF cpu profiler; use --mem"))
       ;; Emacs 29: a stopped profiler's C-side log persists and is
       ;; REUSED by the next start (profiler.c only allocates when the
       ;; log is nil), so samples recorded between the last drain and
       ;; the stop would leak into the new window.  Reading the log
       ;; discards it (29 nils the variable when not running).  Do NOT
       ;; do this on 30.x: its export_log frees the C log and lacks
       ;; 31's NULL guard, so a second read while stopped segfaults.
       ;; The ignore-errors absorbs 29's `profiler-cpu-log' puthash on
       ;; nil when there was no cpu log at all.
       ;; Deliberate asymmetry: on 30.x, samples recorded between the
       ;; drain's read and `profiler-*-stop' stay in the C log, and
       ;; `profiler-*-start' reuses a non-NULL log there -- a sub-ms
       ;; stale-sample window that can leak into the next profile.
       ;; 29 discards; 30 can't (the segfault above), and the window
       ;; is invisible to the empty-window assertion.
       (when (< emacs-major-version 30)
         (when (and (fboundp 'profiler-cpu-log)
                    (not (profiler-running-p 'cpu)))
           (ignore-errors (profiler-cpu-log)))
         (unless (profiler-memory-running-p)
           (ignore-errors (profiler-memory-log))))
       (setq profiler-cpu-log nil
             profiler-memory-log nil)
       ;; Flush garbage that predates this profile window.  At the end
       ;; of every GC, alloc.c (29-31 alike) reports the bytes that GC
       ;; freed to a RUNNING memory profiler as one malloc_probe sample
       ;; attributed to whatever code happened to trigger the GC.  The
       ;; logs discarded just above are ~1.8 MB of live hash/vector
       ;; objects per log on Emacs 29 (where logs are Lisp data), so
       ;; without this sweep the new window's first GC would charge the
       ;; PREVIOUS profile's freed logs -- plus any other pre-window
       ;; garbage -- to the fresh window (observed: an empty start..stop
       ;; window "allocating" 1.79 MB on 29.4, exactly one C-side log).
       ;; With the profilers still off, this GC itself records nothing.
       (garbage-collect)
       (when (memq mode '(cpu cpu+mem))
         (profiler-cpu-start profiler-sampling-interval))
       (when (memq mode '(mem cpu+mem))
         (profiler-memory-start))
       (list :started (symbol-name mode)
             :sampling-interval (if (memq mode '(cpu cpu+mem))
                                    profiler-sampling-interval
                                  :null))))
    ("stop"
     (let ((cpu (profiler-running-p 'cpu))
           (mem (profiler-running-p 'mem)))
       (elate--profiler-drain)
       (when cpu (profiler-cpu-stop))
       (when mem (profiler-memory-stop))
       (list :stopped (elate--jbool (or cpu mem))
             :cpu (elate--jbool cpu)
             :mem (elate--jbool mem)
             :cpu-samples (elate--profiler-log-total profiler-cpu-log)
             :mem-bytes (elate--profiler-log-total profiler-memory-log))))
    ("report" (elate--profiler-report depth))
    (other (error "elate: unknown profiler action %S (use start/stop/report)"
                  other))))

;;;; Benchmark

(defun elate--memory-delta (before after)
  "Plist of `memory-use-counts' deltas, AFTER minus BEFORE."
  (let ((keys '(:conses :floats :vector-cells :symbols
                :string-chars :intervals :strings))
        (out nil))
    (while keys
      (setq out (nconc out (list (car keys) (- (car after) (car before))))
            keys (cdr keys)
            before (cdr before)
            after (cdr after)))
    out))

(defun elate--rpc-bench (form-b64 &optional repetitions timeout)
  "Benchmark the elisp source decoded from FORM-B64.
The `benchmark-run-compiled' mechanism: the form is wrapped in a
lambda and byte-compiled, then timed over REPETITIONS calls via
`benchmark-call'; if byte-compilation fails the interpreted closure is
benchmarked instead (:compiled nil, :compile-error says why).  The
result carries elapsed/mean seconds, GC runs and GC seconds during the
run, `memory-use-counts' deltas, and `gcs-done'/`gc-elapsed' deltas as
allocation context.  Errors signalled by the form are reported with a
backtrace, like eval.  TIMEOUT arms a `with-timeout' around the run;
like eval it can only fire at a timer-servicing point -- a hard elisp
loop falls to the controller's subprocess timeout.  NOTE: results are
session-history dependent (loaded code, GC state); benchmark in a
fresh session for authoritative numbers."
  (require 'benchmark)
  (let* ((src (elate--decode-string form-b64))
         (form (read (concat "(progn\n" src "\n)")))
         (reps (if (and (numberp repetitions) (>= repetitions 1))
                   (floor repetitions)
                 1))
         (fn (eval (list 'lambda nil form) t))
         (compiled nil)
         (compile-error nil))
    ;; Compiled path first; interpreted fallback when compilation fails.
    ;; The compile log goes to a private buffer (killed below) so a
    ;; warning-producing form leaves no *Compile-Log* in the session.
    (let ((byte-compile-log-buffer " *elate-bench-log*")
          (byte-compile-verbose nil)
          (inhibit-message t))
      (unwind-protect
          (condition-case cerr
              (let ((bc (byte-compile fn)))
                (if (functionp bc)
                    (setq fn bc
                          compiled t)
                  (setq compile-error "byte-compile returned no function")))
            (error (setq compile-error (error-message-string cerr))))
        (when (get-buffer byte-compile-log-buffer)
          (kill-buffer byte-compile-log-buffer))))
    (let ((mem0 (memory-use-counts))
          (gcs0 gcs-done)
          (gc-el0 gc-elapsed)
          (result nil)
          (errstr nil)
          (bt nil))
      (letrec ((capture
                (lambda (&rest _args)
                  (elate--rearm-debugger)
                  (unless bt
                    (setq bt (elate--backtrace-string
                              capture
                              (lambda (fr)
                                ;; benchmark-call and everything outward
                                ;; (with-timeout plumbing, the RPC) is
                                ;; machinery; the user's form frames are
                                ;; inside it.
                                (memq (backtrace-frame-fun fr)
                                      '(benchmark-call elate--rpc-bench)))))))))
        (let ((debugger capture)
              (debug-on-error t))
          (condition-case err
              (setq result
                    (if (and (numberp timeout) (> timeout 0))
                        (with-timeout (timeout
                                       (error "elate: bench timed out after %gs"
                                              timeout))
                          (benchmark-call fn reps))
                      (benchmark-call fn reps)))
            ((debug error) (setq errstr (error-message-string err))))))
      (append
       (list :repetitions reps
             :compiled (elate--jbool compiled)
             :compile-error (elate--jnull compile-error)
             :error (elate--jnull errstr)
             :backtrace (elate--jnull bt))
       (when result
         (pcase-let ((`(,elapsed ,gc-runs ,gc-time) result))
           (list :elapsed elapsed
                 :mean (/ elapsed (float reps))
                 :gc-runs gc-runs
                 :gc-elapsed gc-time)))
       (list :gcs-done-delta (- gcs-done gcs0)
             :gc-elapsed-delta (- gc-elapsed gc-el0)
             :memory-deltas (elate--memory-delta mem0 (memory-use-counts)))))))

(defconst elate--max-trace-output 65536
  "Cap on the *trace-output* text one `trace read' returns.
Truncated head-first with :truncated t and the full :output-length; the
reply travels the same ~50 KB/s emacsclient print path as eval.")

(defun elate--trace-resolve (name)
  "Intern NAME and verify it is a traceable function symbol, else signal."
  (let ((sym (intern-soft name)))
    (unless (and sym (fboundp sym))
      (error "elate: cannot trace %s: no such function" name))
    (when (macrop sym)
      (error "elate: cannot trace %s: it is a macro, not a function" name))
    sym))

(defun elate--trace-active-names ()
  "Sorted names of currently traced functions (best effort; nil pre-Emacs 30)."
  (when (fboundp 'trace-is-traced)
    (let (out)
      (mapatoms (lambda (s)
                  (when (and (fboundp s) (trace-is-traced s))
                    (push (symbol-name s) out))))
      (sort out #'string<))))

(defconst elate--max-trace-records 500
  "Cap on buffered structured trace records; oldest are dropped beyond it.")

(defconst elate--max-trace-arg-len 500
  "Per-value print cap inside a structured trace record.")

(defvar elate--trace-records nil
  "Captured call records, newest first; `trace read' drains and reverses.")

(defvar elate--trace-records-dropped nil
  "Non-nil when records were dropped to `elate--max-trace-records'.")

(defvar elate--trace-depth 0
  "Dynamic nesting depth of in-flight traced calls.")

(defvar elate--trace-advised nil
  "Symbols currently carrying the record-capturing advice.")

(defun elate--trace-clip (obj)
  "OBJ printed for a trace record, clipped to `elate--max-trace-arg-len'."
  (let ((print-length 50)
        (print-level 6))
    (let ((s (prin1-to-string obj)))
      (if (> (length s) elate--max-trace-arg-len)
          (concat (substring s 0 elate--max-trace-arg-len) "...")
        s))))

(defun elate--trace-push (sym depth args ret err)
  "Buffer one call record, bounded by `elate--max-trace-records'."
  (push (list :fn (symbol-name sym) :depth depth :args args
              :ret (elate--jnull ret) :error (elate--jnull err))
        elate--trace-records)
  (when (> (length elate--trace-records) elate--max-trace-records)
    (setcdr (nthcdr (1- elate--max-trace-records) elate--trace-records) nil)
    (setq elate--trace-records-dropped t)))

(defun elate--trace-advice-for (sym)
  "The :around advice capturing structured records for calls of SYM.
Pure capture: no buffer or window is touched, preserving the
layout-neutrality of background tracing.  Tracing a function the
recorder itself calls (`prin1-to-string', `format',
`error-message-string') recurses -- the same hazard as trace.el; a
nonlocal exit (`throw', quit) skips the record."
  (lambda (orig &rest args)
    (let ((elate--trace-depth (1+ elate--trace-depth))
          (clipped (vconcat (mapcar #'elate--trace-clip args))))
      (condition-case err
          (let ((ret (apply orig args)))
            (elate--trace-push sym elate--trace-depth clipped
                               (elate--trace-clip ret) nil)
            ret)
        (error
         (elate--trace-push sym elate--trace-depth clipped nil
                            (error-message-string err))
         (signal (car err) (cdr err)))))))

(defun elate--trace-record-on (sym)
  "Install the record-capturing advice on SYM (idempotent)."
  (unless (advice-member-p 'elate--trace-record sym)
    (advice-add sym :around (elate--trace-advice-for sym)
                '((name . elate--trace-record))))
  (unless (memq sym elate--trace-advised)
    (push sym elate--trace-advised)))

(defun elate--trace-record-off (sym)
  "Remove the record-capturing advice from SYM."
  (advice-remove sym 'elate--trace-record)
  (setq elate--trace-advised (delq sym elate--trace-advised)))

(defun elate--rpc-trace (action &optional names keep)
  "Drive function tracing.  ACTION is \"on\", \"off\", or \"read\".
NAMES is a whitespace-separated string of function names.  \"on\" traces
each via `trace-function-background' -- never `trace-function', which
displays `*trace-output*' and thereby rewrites the window layout that
window-sensitive code under test (popups, dnd, terminals) depends on
\(already-traced is a no-op re-arm, reported under :already, never an
error); all names are resolved before any is traced, so a bad name
leaves nothing half-traced.  \"off\" untraces the
named functions, or ALL of them when NAMES is empty.  \"read\" returns
the accumulated `*trace-output*' text plus structured per-call records
\(:records, oldest first) and, unless KEEP, clears both so each read
sees only new calls."
  (let ((names (split-string (or names "") nil t)))
    (pcase action
      ("on"
       (unless names
         (error "elate: trace on needs at least one function name"))
       (let ((syms (mapcar #'elate--trace-resolve names))   ; resolve all first
             (traced '()) (already '()) (ss nil) (ns names))
         (setq ss syms)
         (while ns
           (let ((sym (car ss)) (name (car ns)))
             (if (and (fboundp 'trace-is-traced) (trace-is-traced sym))
                 (push name already)
               (trace-function-background sym)
               (push name traced))
             (elate--trace-record-on sym))
           (setq ns (cdr ns) ss (cdr ss)))
         (list :traced (vconcat (nreverse traced))
               :already (vconcat (nreverse already)))))
      ("off"
       (if names
           (let ((off '()))
             (dolist (name names)
               (let ((sym (intern-soft name)))
                 (when sym
                   (untrace-function sym)
                   (elate--trace-record-off sym)
                   (push name off))))
             (list :untraced (vconcat (nreverse off)) :all :false))
         (untrace-all)
         (dolist (sym (copy-sequence elate--trace-advised))
           (elate--trace-record-off sym))
         (list :untraced :null :all t)))
      ("read"
       (let* ((buf (get-buffer trace-buffer))
              (text (if (buffer-live-p buf)
                        (with-current-buffer buf
                          (buffer-substring-no-properties (point-min) (point-max)))
                      ""))
              (len (length text))
              (truncated (> len elate--max-trace-output))
              (records (vconcat (reverse elate--trace-records)))
              (dropped elate--trace-records-dropped))
         (unless keep
           (when (buffer-live-p buf)
             (with-current-buffer buf
               (let ((inhibit-read-only t)) (erase-buffer))))
           (setq elate--trace-records nil
                 elate--trace-records-dropped nil))
         (list :output (if truncated (substring text 0 elate--max-trace-output) text)
               :truncated (elate--jbool truncated)
               :output-length len
               :records records
               :records-truncated (elate--jbool dropped)
               :cleared (elate--jbool (not keep))
               :active (vconcat (elate--trace-active-names)))))
      (_ (error "elate: unknown trace action %S (use on/off/read)" action)))))

;;;; clean-install

(defun elate--write-clean-install-file ()
  "Persist `elate--clean-installed' to <session>/clean-install.json.
File-based (rather than RPC-only) so `elate info' can report the
install results even for a dead session."
  (when elate-session-dir
    (let ((coding-system-for-write 'utf-8)
          (inhibit-message t))
      (write-region
       (json-serialize
        (elate--clean
         (list :installed (vconcat (reverse elate--clean-installed)))))
       nil (expand-file-name "clean-install.json" elate-session-dir)
       nil 'silent))))

(defun elate--package-desc-for (path)
  "Package description for PATH: an .el file, a package tar, or a directory.
The same three input kinds `package-install-file' accepts."
  (with-temp-buffer
    (cond
     ((file-directory-p path)
      ;; Mirror package-install-file's own directory handling:
      ;; package-dir-info asserts dired-mode and reads default-directory.
      (setq default-directory (file-name-as-directory path))
      (dired-mode)
      (package-dir-info))
     ((string-match-p "\\.tar\\'" path)
      (insert-file-contents-literally path)
      (tar-mode)
      (package-tar-file-info))
     (t
      (insert-file-contents path)
      (package-buffer-info)))))

(defun elate--missing-deps (desc)
  "DESC's dependencies that cannot be satisfied offline, as strings.
A dependency is satisfiable when it is built in (minimum version
honored), already installed in this session, or an `emacs' requirement
this Emacs meets."
  (let (missing)
    (dolist (req (package-desc-reqs desc))
      (let ((name (car req))
            (ver (cadr req)))
        (cond
         ((eq name 'emacs)
          (unless (version-list-<= ver (version-to-list emacs-version))
            (push (format "emacs %s (this is %s)"
                          (package-version-join ver) emacs-version)
                  missing)))
         ((package-installed-p name ver))
         (t (push (format "%s (%s)" name (package-version-join ver))
                  missing)))))
    (nreverse missing)))

(defconst elate--lexical-cookie-warning-re
  "file has no .lexical-binding. directive on its first line"
  "The byte compiler's missing-cookie warning, quote-style agnostic.
The message text passes through `text-quoting-style' rendering, so the
grave quotes in bytecomp.el's source may arrive as curly ones.")

(defun elate--prop-line-no-byte-compile-p (line)
  "Non-nil when LINE's -*- ... -*- section sets `no-byte-compile' to t.
LINE is a file's first line; only the file-local-variable prop line is
consulted (a mere mention of \"no-byte-compile: t\" in a comment or
docstring elsewhere must not count)."
  (when (string-match "-\\*-\\(.*?\\)-\\*-" line)
    (string-match-p
     "\\(?:\\`\\|;\\)[ \t]*no-byte-compile:[ \t]*t[ \t]*\\(?:;\\|\\'\\)"
     (match-string 1 line))))

(defun elate--noncompiled-cookieless-files (dir)
  "Basenames of .el files in DIR that are `no-byte-compile' and cookie-less.
These are the files for which Emacs 30.x emits a spurious
missing-lexical-binding warning: bytecomp.el warns BEFORE checking
`no-byte-compile' (Emacs 31 reordered the checks; Emacs 29 has no such
warning), so `package--compile's byte-recompile-directory pass warns
about generated files it then refuses to compile -- notably the
NAME-pkg.el that package.el itself writes, whose first line carries
only \"-*- no-byte-compile: t -*-\".  That prop line is the only
legitimate source, so only the first-line -*- ... -*- section is
parsed (a file merely mentioning no-byte-compile elsewhere is not
exempt from compilation and must not fund the filter's budget)."
  (when (and dir (file-directory-p dir))
    (let (out)
      (dolist (file (directory-files dir t "\\.el\\'"))
        (with-temp-buffer
          (insert-file-contents file nil 0 4096)
          (let ((first (buffer-substring (point-min) (line-end-position))))
            (when (and (not (string-match-p "lexical-binding" first))
                       (elate--prop-line-no-byte-compile-p first))
              (push (file-name-nondirectory file) out)))))
      out)))

(defun elate--drop-spurious-lexical-warnings (warnings dir)
  "WARNINGS without the bogus missing-cookie entries for DIR's generated files.
For every never-compiled cookie-less file in DIR (see
`elate--noncompiled-cookieless-files') at most ONE matching warning is
removed; a warning that names a different file (the post-init
Compile-Log shape carries \"file.el:LINE:COL:\") or exceeds that
budget -- i.e. a real missing-cookie warning about the package's own
code -- is kept.  Init-time installs collect warnings from
`delayed-warnings-list', which has no file context; the budget keeps
the removal honest there.

The budget is funded ONLY on Emacs 30.x: the warn-before-checking-
`no-byte-compile' ordering exists only there.  Emacs 29's bytecomp has
no missing-cookie warning at all, and Emacs 31+ checks
`no-byte-compile' first, so neither emits the spurious warning -- on
those majors a matching warning is always genuine (the package's own
cookie-less code) and funding the budget from files on disk would eat
it (REVIEW-CI1 finding 1, verified live on 31.0.90)."
  (let* ((spurious (and (= emacs-major-version 30)
                        (elate--noncompiled-cookieless-files dir)))
         (budget (length spurious)))
    (if (zerop budget)
        warnings
      (seq-remove
       (lambda (w)
         (and (> budget 0)
              (string-match-p elate--lexical-cookie-warning-re w)
              (or (not (string-match "\\`\\([^ :]+\\.el\\):" w))
                  (member (file-name-nondirectory (match-string 1 w))
                          spurious))
              (setq budget (1- budget))))
       warnings))))

(defun elate-clean-install (path)
  "Install the package at PATH for real, into the sandbox `package-user-dir'.
PATH is an .el file, a package tar, or a package directory; the
install goes through `package-install-file', so autoload generation,
Package-Requires handling, and byte-compilation of the installed copy
are exercised exactly as for a user install.
`package-archives' is nil, so dependencies that are not
built in (or already installed here) cannot be fetched: they are
detected up front and signalled as one clear error naming every
missing dependency.  Byte-compile warnings produced during the install
are collected per package and written (with name/version/install dir)
to <session>/clean-install.json for `elate info'."
  (require 'package)
  (require 'bytecomp)
  (let* ((path (expand-file-name path))
         (desc (elate--package-desc-for path))
         (name (package-desc-name desc))
         (missing (elate--missing-deps desc)))
    (when missing
      (error "elate: cannot clean-install %s: missing dependencies (clean-install has no package archives to fetch them from): %s"
             name (string-join missing ", ")))
    (let ((log-buf (get-buffer-create byte-compile-log-buffer))
          (delayed-before (bound-and-true-p delayed-warnings-list))
          (warnings nil))
      (with-current-buffer log-buf
        (let ((inhibit-read-only t)) (erase-buffer)))
      (unwind-protect
          (let ((inhibit-message t))
            (package-install-file path)
            ;; Post-init installs: warnings land in the compile log.
            (with-current-buffer log-buf
              (goto-char (point-min))
              (while (not (eobp))
                (let ((line (buffer-substring-no-properties
                             (line-beginning-position) (line-end-position))))
                  (when (string-match-p "\\(Warning\\|Error\\): " line)
                    (push line warnings)))
                (forward-line 1)))
            ;; Init-time installs (the clean-install config mode runs
            ;; from init.el): `display-warning' DEFERS warnings to
            ;; `delayed-warnings-list' until after init, so the log
            ;; buffer is still empty here -- collect the delta instead.
            (let ((delayed (bound-and-true-p delayed-warnings-list)))
              (while (and delayed (not (eq delayed delayed-before)))
                (let ((entry (car delayed)))  ; (TYPE MESSAGE LEVEL BUF)
                  (push (format "%s: %s" (nth 0 entry) (nth 1 entry))
                        warnings))
                (setq delayed (cdr delayed)))))
        (when (buffer-live-p log-buf) (kill-buffer log-buf)))
      (let* ((installed (cadr (assq name package-alist)))
             (entry (list :name (symbol-name name)
                          :version (package-version-join
                                    (package-desc-version desc))
                          :dir (elate--jnull
                                (and installed (package-desc-dir installed)))
                          :warnings (vconcat
                                     (elate--drop-spurious-lexical-warnings
                                      (nreverse warnings)
                                      (and installed
                                           (package-desc-dir installed)))))))
        (push entry elate--clean-installed)
        (elate--write-clean-install-file)
        entry))))

;;;; Faces / text properties / overlays

(defconst elate--max-prop-runs 1000
  "Cap on the number of property runs in one buffer-props dump.")

(defconst elate--max-run-text 200
  "Cap on the text excerpt carried by a single property run.")

(defconst elate--max-overlays 200
  "Cap on the number of overlays in one dump.")

(defun elate--face-list (face)
  "FACE (a face spec value) normalized to a vector of printable strings.
Handles named faces, lists of faces, anonymous plist faces, and the
legacy (foreground-color . COLOR) cons; nil stays nil."
  (cond ((null face) nil)
        ((symbolp face) (vector (symbol-name face)))
        ((and (consp face) (keywordp (car face)))   ; anonymous plist face
         (vector (elate--clip-print face)))
        ((and (consp face) (proper-list-p face))    ; list of faces
         (vconcat (mapcar (lambda (f)
                            (if (symbolp f)
                                (symbol-name f)
                              (elate--clip-print f)))
                          face)))
        (t (vector (elate--clip-print face)))))

(defun elate--props-signature (pos)
  "Snapshot of the interesting text properties at POS in the current buffer.
Returns (FACE DISPLAY INVISIBLE BUTTON FIELD KEYMAP-P)."
  (list (get-text-property pos 'face)
        (get-text-property pos 'display)
        (get-text-property pos 'invisible)
        (get-text-property pos 'button)
        (get-text-property pos 'field)
        (and (or (get-text-property pos 'keymap)
                 (get-text-property pos 'local-map))
             t)))

(defun elate--prop-run-entry (beg end sig)
  "Plist for the property run BEG..END whose signature is SIG."
  (pcase-let ((`(,face ,display ,invisible ,button ,field ,keymap) sig))
    (let* ((text (buffer-substring-no-properties beg end))
           (truncated (> (length text) elate--max-run-text)))
      (append
       (list :start beg :end end
             :line (line-number-at-pos beg t)
             :text (if truncated (substring text 0 elate--max-run-text) text)
             :text-truncated (elate--jbool truncated))
       (and face (list :face (elate--face-list face)))
       (and display (list :display (elate--clip-print display)))
       (and invisible (list :invisible (elate--clip-print invisible)))
       (and button (list :button t))
       (and field (list :field (elate--clip-print field)))
       (and keymap (list :keymap t))))))

(defun elate--prop-runs (beg end)
  "Run-length-encoded interesting text properties of BEG..END.
Contiguous spans with an identical property signature become one run;
boundaries caused by uninteresting properties (fontified, ...) are
merged away.  Returns {:runs VECTOR :truncated BOOL}."
  (let ((runs nil)
        (n 0)
        (truncated nil)
        (pos beg))
    (while (< pos end)
      (if (>= n elate--max-prop-runs)
          (setq truncated t
                pos end)
        (let ((sig (elate--props-signature pos))
              (next (next-property-change pos nil end)))
          (while (and (< next end)
                      (equal sig (elate--props-signature next)))
            (setq next (next-property-change next nil end)))
          (push (elate--prop-run-entry pos next sig) runs)
          (setq n (1+ n)
                pos next))))
    (list :runs (vconcat (nreverse runs))
          :truncated (elate--jbool truncated))))

(defun elate--overlay-entry (ov)
  "Plist describing overlay OV: bounds plus the UI-relevant properties."
  (let ((face (overlay-get ov 'face))
        (invisible (overlay-get ov 'invisible))
        (display (overlay-get ov 'display))
        (before (overlay-get ov 'before-string))
        (after (overlay-get ov 'after-string))
        (priority (overlay-get ov 'priority)))
    (append
     (list :start (overlay-start ov) :end (overlay-end ov))
     (and face (list :face (elate--face-list face)))
     (and invisible (list :invisible (elate--clip-print invisible)))
     (and display (list :display (elate--clip-print display)))
     (and before (list :before-string
                       (elate--clip-string
                        (substring-no-properties (format "%s" before)) 500)))
     (and after (list :after-string
                      (elate--clip-string
                       (substring-no-properties (format "%s" after)) 500)))
     (and priority (list :priority (elate--clip-print priority))))))

(defun elate--overlay-dump (beg end)
  "Overlays touching BEG..END as {:overlays VECTOR :overlays-truncated BOOL}."
  (let* ((ovs (sort (overlays-in beg end)
                    (lambda (a b) (< (overlay-start a) (overlay-start b)))))
         (truncated (> (length ovs) elate--max-overlays))
         (ovs (seq-take ovs elate--max-overlays)))
    (list :overlays (vconcat (mapcar #'elate--overlay-entry ovs))
          :overlays-truncated (elate--jbool truncated))))

(defconst elate--max-faces-cells 500
  "Cap on the number of cells a single `faces-range' may return.")

(defun elate--faces-ensure-font-lock (beg end)
  "Ensure font-lock over the whole lines spanning BEG..END (best effort)."
  (when (and font-lock-mode (fboundp 'font-lock-ensure))
    (ignore-errors
      (font-lock-ensure
       (save-excursion (goto-char beg) (line-beginning-position))
       (save-excursion (goto-char end) (line-end-position))))))

(defun elate--faces-cell (pos)
  "Face/text-property/overlay descriptor at POS in the current buffer.
The caller must have widened and ensured font-lock as needed.  :face is
the text-property face; :char-face additionally resolves overlays (what
the user actually sees); :properties lists every text property name and
:property-values pairs each with its clipped printed value (so a flag t
reads differently from a number)."
  (pcase-let ((`(,face ,display ,invisible ,button ,field ,keymap)
               (elate--props-signature pos)))
    (list :pos pos
          :line (line-number-at-pos pos t)
          :column (save-excursion (goto-char pos) (current-column))
          :char (if (>= pos (point-max)) :null
                  (char-to-string (char-after pos)))
          :face (elate--jnull (elate--face-list face))
          :char-face (elate--jnull
                      (elate--face-list (get-char-property pos 'face)))
          :display (if display (elate--clip-print display) :null)
          :invisible (if invisible (elate--clip-print invisible) :null)
          :button (elate--jbool button)
          :field (if field (elate--clip-print field) :null)
          :keymap (elate--jbool keymap)
          :properties (vconcat
                       (let ((plist (text-properties-at pos)) (names nil))
                         (while plist
                           (push (symbol-name (car plist)) names)
                           (setq plist (cddr plist)))
                         (nreverse names)))
          ;; Names alone cannot tell `ghostel-prompt' = t from a number;
          ;; carry the clipped printed value of each.
          :property-values
          (vconcat
           (let ((plist (text-properties-at pos)) (out nil))
             (while plist
               (push (list :name (symbol-name (car plist))
                           :value (elate--clip-print (cadr plist)))
                     out)
               (setq plist (cddr plist)))
             (nreverse out)))
          :overlays (vconcat
                     (mapcar #'elate--overlay-entry (overlays-at pos))))))

(defun elate--rpc-faces-at (line col &optional name)
  "Faces, text properties, and overlays at LINE:COL in buffer NAME.
LINE is 1-based, COL 0-based (clamped to the line)."
  (with-current-buffer (elate--resolve-buffer name)
    (save-excursion
      (save-restriction
        (widen)
        (goto-char (point-min))
        (forward-line (1- (max 1 line)))
        (move-to-column (max 0 col))
        (let ((pos (point)))
          (elate--faces-ensure-font-lock pos pos)
          (cons :buffer (cons (buffer-name) (elate--faces-cell pos))))))))

(defun elate--rpc-faces-at-pos (pos &optional name)
  "Like `faces-at', but addressed by absolute buffer position POS.
POS is clamped to the buffer; the elisp-driven companion to LINE:COL
when you already hold a position."
  (with-current-buffer (elate--resolve-buffer name)
    (save-excursion
      (save-restriction
        (widen)
        (let ((pos (max (point-min) (min pos (point-max)))))
          (elate--faces-ensure-font-lock pos pos)
          (cons :buffer (cons (buffer-name) (elate--faces-cell pos))))))))

(defun elate--rpc-faces-range (start count &optional name)
  "Cell descriptors for COUNT consecutive positions from START in NAME.
Returns {:buffer :start :count :cells VECTOR}, one cell per position
\(same shape as `faces-at').  One call to compare adjacent cells -- e.g.
a typed character against the dimmed suggestion next to it.  COUNT is
capped at `elate--max-faces-cells'; over the cap is an error, never a
silent truncation."
  (when (> count elate--max-faces-cells)
    (error "elate: faces range count %d exceeds the cap of %d"
           count elate--max-faces-cells))
  (with-current-buffer (elate--resolve-buffer name)
    (save-excursion
      (save-restriction
        (widen)
        (let* ((start (max (point-min) (min start (point-max))))
               (n (max 1 count))
               (cells nil)
               (p start)
               (i 0))
          (elate--faces-ensure-font-lock start (min (point-max) (+ start n)))
          (while (and (< i n) (<= p (point-max)))
            (push (elate--faces-cell p) cells)
            (setq p (1+ p) i (1+ i)))
          (list :buffer (buffer-name)
                :start start
                :count (length cells)
                :cells (vconcat (nreverse cells))))))))

;;;; Popup capture

(defconst elate--max-popup-text 4096
  "Cap on the captured text of a single popup.")

(defun elate--popup-window-text (win)
  "The text of popup window WIN's whole buffer as displayed, clipped."
  (with-current-buffer (window-buffer win)
    (let ((elate--max-window-text elate--max-popup-text))
      (elate--cut-text
       (elate--displayed-text win (point-min) (point-max))))))

(defun elate--child-frame-info (frame)
  "Plist with the place and size of child frame FRAME.
:position is relative to the :parent frame, and :size the outer width
and height; both in pixels, on a TTY in character cells."
  (pcase-let ((`(,left . ,top) (frame-position frame))
              (`(,x0 ,y0 ,x1 ,y1) (frame-edges frame 'outer-edges)))
    (list :parent (elate--jnull
                   (frame-parameter (frame-parent frame) 'name))
          :units (if (display-graphic-p frame) "pixels" "chars")
          :position (vector left top)
          :size (vector (- x1 x0) (- y1 y0))
          :cols (frame-width frame)
          :lines (frame-height frame))))

(defvar elate--native-menu)        ; defined with the menu interception below

(defun elate--popups (with-text)
  "Currently visible popups as a list of {:kind :buffer :text :frame} plists.
Detects an intercepted native menu or dialog, which-key (Emacs 30+),
transient (Emacs 31), hydra's lv
window, corfu's child frame, company's pseudo tooltip,
completion-preview's overlay, and any other visible child frame
\(posframe & friends).  Mechanisms that are not installed simply do
not match; every probe is error-shielded.  :frame is there for child
frames, see `elate--child-frame-info'.  Text and geometry are skipped
when WITH-TEXT is nil (the cheap \"are there popups?\" probe used by
`state')."
  (let ((found nil))
    (with-current-buffer (elate--current-buffer)
      (let ((add (lambda (kind buffer text &optional frame)
                   (push (append (list :kind kind)
                                 (and buffer (list :buffer buffer))
                                 (and with-text (list :text (or text "")))
                                 (and with-text frame
                                      (list :frame
                                            (elate--child-frame-info frame))))
                         found))))
        ;; an intercepted native menu or dialog (see `elate menu')
        (when elate--native-menu
          (funcall add (concat "native-" (plist-get elate--native-menu :kind))
                   nil
                   (and with-text
                        (let ((index -1))
                          (mapconcat
                           (lambda (item)
                             (setq index (1+ index))
                             (format "%d: %s%s" index (plist-get item :label)
                                     (if (plist-get item :enabled) ""
                                       " (disabled)")))
                           (plist-get elate--native-menu :items) "\n")))))
        ;; which-key (ships with Emacs 30+)
        (ignore-errors
          (let* ((buf (bound-and-true-p which-key--buffer))
                 (win (and buf (buffer-live-p buf)
                           (get-buffer-window buf t))))
            (when win
              (funcall add "which-key" (buffer-name buf)
                       (and with-text (elate--popup-window-text win))))))
        ;; transient (ships with Emacs 31)
        (ignore-errors
          (let ((win (bound-and-true-p transient--window)))
            (when (and win (window-live-p win))
              (funcall add "transient" (buffer-name (window-buffer win))
                       (and with-text (elate--popup-window-text win))))))
        ;; hydra hint (lv.el)
        (ignore-errors
          (let ((win (bound-and-true-p lv-wnd)))
            (when (and win (window-live-p win))
              (funcall add "hydra-lv" (buffer-name (window-buffer win))
                       (and with-text (elate--popup-window-text win))))))
        ;; corfu's child frame
        (ignore-errors
          (let ((frame (bound-and-true-p corfu--frame)))
            (when (and frame (frame-live-p frame) (frame-visible-p frame))
              (funcall add "corfu" nil
                       (and with-text
                            (elate--popup-window-text
                             (frame-root-window frame)))
                       frame))))
        ;; company's pseudo tooltip (an overlay in the current buffer)
        (ignore-errors
          (let ((ov (bound-and-true-p company-pseudo-tooltip-overlay)))
            (when (overlayp ov)
              (funcall add "company" nil
                       (and with-text
                            (elate--clip-string
                             (substring-no-properties
                              (format "%s"
                                      (or (overlay-get ov 'company-display)
                                          (overlay-get ov 'after-string)
                                          "")))
                             elate--max-popup-text))))))
        ;; completion-preview (Emacs 30+) -- buffer-local overlay
        (ignore-errors
          (let ((ov (bound-and-true-p completion-preview--overlay)))
            (when (overlayp ov)
              (funcall add "completion-preview" nil
                       (and with-text
                            (substring-no-properties
                             (format "%s"
                                     (or (overlay-get ov 'after-string)
                                         ""))))))))
        ;; any other visible child frame (posframe etc.)
        (ignore-errors
          (dolist (frame (frame-list))
            (when (and (frame-live-p frame)
                       (frame-parameter frame 'parent-frame)
                       (frame-visible-p frame)
                       (not (eq frame (bound-and-true-p corfu--frame))))
              (let ((win (frame-root-window frame)))
                (funcall add "childframe"
                         (buffer-name (window-buffer win))
                         (and with-text
                              (elate--popup-window-text win))
                         frame)))))))
    (nreverse found)))

(defun elate--rpc-popups ()
  "Capture currently visible popups, with their text."
  (list :popups (vconcat (elate--popups t))))

;;;; Frame titles, placement and display facts

(defun elate--title-new-frame (make-frame &optional parameters)
  "Call MAKE-FRAME on PARAMETERS, titling a top-level GUI frame at once.
`frame-title-format' only applies at the next redisplay, which is too
late for a window manager rule that matches the title of a new window.
Child frames and frames given a name or title are left alone."
  (let ((given (append parameters default-frame-alist
                       (alist-get window-system
                                  window-system-default-frame-alist))))
    (if (or (not (display-graphic-p))
            (alist-get 'parent-frame given)
            (alist-get 'name given)
            (alist-get 'title given))
        (funcall make-frame parameters)
      ;; Not `name': that also sets `x-resource-name'.
      (let* ((title (concat "elate:" (file-name-nondirectory
                                      (directory-file-name elate-session-dir))))
             (frame (funcall make-frame `((title . ,title) ,@parameters))))
        (run-with-timer 0 nil #'elate--release-frame-title frame title)
        frame))))

(defun elate--release-frame-title (frame title)
  "Let `frame-title-format' title FRAME, if it still has the title TITLE.
The redisplay computes the name that shows once TITLE is cleared."
  (when (and (frame-live-p frame)
             (equal (frame-parameter frame 'title) title))
    (redisplay t)
    (set-frame-parameter frame 'title nil)))

(defun elate--find-monitor (monitor)
  "The `display-monitor-attributes-list' entry named by MONITOR.
MONITOR is an index (0 = the first monitor Emacs lists) or a name,
matched exactly, else as a unique case-insensitive substring."
  (let* ((monitors (display-monitor-attributes-list))
         (names (mapcar (lambda (m) (or (alist-get 'name m) "?")) monitors)))
    (cond
     ((integerp monitor)
      (or (nth monitor monitors)
          (error "elate: no monitor %d; monitors: %s" monitor
                 (string-join names ", "))))
     (t
      (or (seq-find (lambda (m) (equal (alist-get 'name m) monitor)) monitors)
          (let ((hits (seq-filter
                       (lambda (m)
                         (string-match-p (regexp-quote (downcase monitor))
                                         (downcase (or (alist-get 'name m) ""))))
                       monitors)))
            (cond ((= (length hits) 1) (car hits))
                  (hits (error "elate: monitor %S is ambiguous; monitors: %s"
                               monitor (string-join names ", ")))))
          (error "elate: no monitor %S; monitors: %s" monitor
                 (string-join names ", ")))))))

(defun elate-place-initial-frame (monitor x y)
  "Open the initial frame at X,Y within MONITOR's work area.
MONITOR is an index or name (see `elate--find-monitor'), nil for the
first monitor.  Sets `initial-frame-alist', so the frame appears there
instead of moving after it is shown."
  (let* ((mon (if monitor (elate--find-monitor monitor)
                (car (display-monitor-attributes-list))))
         (area (or (alist-get 'workarea mon) (alist-get 'geometry mon)
                   '(0 0 0 0))))
    ;; (+ N) keeps a negative coordinate absolute; a bare negative left/top
    ;; would count from the right/bottom edge.
    (setq initial-frame-alist
          (append (list (cons 'left (list '+ (+ (nth 0 area) (or x 0))))
                        (cons 'top (list '+ (+ (nth 1 area) (or y 0)))))
                  initial-frame-alist))))

(defun elate--frame-on-screen (frame)
  "The fraction (0.0 to 1.0) of FRAME's area that lies on a monitor."
  (pcase-let ((`(,left ,top ,right ,bottom) (frame-edges frame 'outer-edges))
              (shown 0))
    (dolist (monitor (display-monitor-attributes-list frame))
      (pcase-let ((`(,x ,y ,w ,h) (alist-get 'geometry monitor)))
        (setq shown (+ shown (* (max 0 (- (min right (+ x w)) (max left x)))
                                (max 0 (- (min bottom (+ y h)) (max top y))))))))
    ;; Mirrored monitors overlap.
    (min 1.0 (/ (float shown) (max 1 (* (- right left) (- bottom top)))))))

(defun elate--rpc-display-info ()
  "The selected frame's monitor and scale factor, and its visibility.
The visibility is that of its top-level frame: a child frame's edges are
relative to its parent on some window systems."
  (let* ((frame (selected-frame))
         (top frame))
    (while (frame-parent top)
      (setq top (frame-parent top)))
    (if (not (display-graphic-p frame))
        (list :graphic :false)
      (list :graphic t
            :monitor (elate--jnull (frame-monitor-attribute 'name frame))
            :monitor-geometry (vconcat (frame-monitor-attribute 'geometry frame))
            :scale-factor (if (fboundp 'frame-scale-factor)
                              (frame-scale-factor frame)
                            1.0)
            :position (let ((pos (frame-position frame)))
                        (vector (car pos) (cdr pos)))
            :visible (elate--jbool (eq (frame-visible-p top) t))
            :on-screen (/ (round (elate--frame-on-screen top) 0.001) 1000.0)
            :monitors (vconcat
                       (mapcar (lambda (m)
                                 (list :name (elate--jnull (alist-get 'name m))
                                       :geometry (vconcat (alist-get 'geometry m))))
                               (display-monitor-attributes-list frame)))))))

;;; Native popup menus and dialogs -------------------------------------

(defvar elate-intercept-native-menus 'graphic
  "Which native menus and dialogs a session intercepts.
`graphic' (the default): those shown on a graphic frame, whose native
event loop nothing outside Emacs can drive -- a TTY menu reads the
keyboard, so raw keys still drive it.  t: on every frame.  nil: none.
An intercepted menu is recorded -- `elate menu' / `elate popups' show
it -- and the call waits for `elate menu choose ITEM' or `elate menu
dismiss' (or `elate-native-menu-timeout'), then returns what the real
menu would have returned for that choice.")

(defvar elate-native-menu-timeout 60
  "Seconds an intercepted menu waits for an answer before it is dismissed.")

(defvar elate--native-menu nil
  "The intercepted menu awaiting an answer, or nil.
A plist: :kind (\"menu\" or \"dialog\"), :title, :items (a list of
plists :label :enabled :value), :position, and once answered :answer
\(an item plist or `dismiss').")

(defun elate--position-frame (position)
  "The frame an `x-popup-menu' POSITION refers to: an event, ((X Y)
WINDOW-OR-FRAME), a window, a frame, or t/nil (the selected frame)."
  (let ((where (cond ((and (consp position) (consp (car position)))
                      (cadr position))
                     ((and (consp position) (symbolp (car position)))
                      (posn-window (event-start position)))
                     (t position))))
    (cond ((framep where) where)
          ((windowp where) (window-frame where))
          (t (selected-frame)))))

(defun elate--intercepting-p (&optional position)
  "Non-nil when a native menu at POSITION's frame is to be intercepted."
  (pcase elate-intercept-native-menus
    ('nil nil)
    ('graphic (display-graphic-p (elate--position-frame position)))
    (_ t)))

(defun elate--menu-item-label (name)
  "The label string of a menu item NAME (a string or an expression)."
  (cond ((stringp name) name)
        (t (let ((value (ignore-errors (eval name t))))
             (if (stringp value) value (format "%S" name))))))

(defun elate--menu-props-get (props key default)
  "The evaluated KEY property of menu-item PROPS, DEFAULT when absent."
  (let ((cell (plist-member props key)))
    (if cell (ignore-errors (eval (cadr cell) t)) default)))

(defun elate--keymap-menu-items (keymap path labels enabled)
  "Selectable items of menu KEYMAP, depth first.
PATH is the list of events leading to KEYMAP, LABELS their labels, and
ENABLED whether the enclosing submenu is enabled.  Each item is a plist
:label (\"Parent > Item\" for submenu entries) :enabled :value, where
:value is the event list `x-popup-menu' returns for it."
  (let ((items nil) (seen nil))
    (map-keymap
     (lambda (event binding)
       ;; A parent keymap's binding shadowed by the child is not shown.
       (unless (memq event seen)
         (push event seen)
         (let (name def props)
           (pcase binding
             (`(menu-item ,n ,d . ,p) (setq name n def d props p))
             (`(,(and (pred stringp) n) ,(and (pred stringp) _help) . ,d)
              (setq name n def d))
             (`(,(and (pred stringp) n) . ,d) (setq name n def d))
             (_ nil))
           (when (and name (elate--menu-props-get props :visible t))
             (let ((filter (plist-get props :filter)))
               (when filter
                 (setq def (ignore-errors (funcall filter def)))))
             (let ((label (elate--menu-item-label name)))
               (unless (string-prefix-p "--" label)
                 (let* ((here (append path (list event)))
                        (shown (append labels (list label)))
                        (on (and enabled
                                 (elate--menu-props-get props :enable t)
                                 t))
                        (submenu (cond ((keymapp def) def)
                                       ((and (symbolp def) (fboundp def)
                                             (keymapp (indirect-function def)))
                                        (indirect-function def)))))
                   (setq items
                         (append items
                                 (if submenu
                                     (elate--keymap-menu-items
                                      submenu here shown on)
                                   (list (list :label (string-join shown " > ")
                                               :enabled on
                                               :value here))))))))))))
     keymap)
    items))

(defun elate--pane-menu-items (panes)
  "Selectable items of the pane-form menu PANES: ((TITLE ITEM...)...)."
  (let ((items nil))
    (dolist (pane panes)
      (when (consp pane)
        (let ((pane-title (car pane)))
          (dolist (item (cdr pane))
            (when (consp item)
              (setq items
                    (append items
                            (list (list :label (if (and (stringp pane-title)
                                                        (> (length panes) 1)
                                                        (not (string-empty-p
                                                              pane-title)))
                                                   (concat pane-title " > "
                                                           (car item))
                                                 (car item))
                                        :enabled t
                                        :value (cdr item))))))))))
    items))

(defun elate--native-menu-spec (menu)
  "(TITLE . ITEMS) for MENU in any form `x-popup-menu' accepts."
  (cond
   ((keymapp menu)
    (cons (or (keymap-prompt menu) "")
          (elate--keymap-menu-items menu nil nil t)))
   ((and (consp menu) (keymapp (car menu)))
    ;; A list of keymaps: their items in order.
    (cons (or (keymap-prompt (car menu)) "")
          (apply #'append (mapcar (lambda (m)
                                    (elate--keymap-menu-items m nil nil t))
                                  menu))))
   ((consp menu)
    (cons (if (stringp (car menu)) (car menu) "")
          (elate--pane-menu-items (cdr menu))))
   (t (cons "" nil))))

(defun elate--native-dialog-spec (contents)
  "(TITLE . ITEMS) for `x-popup-dialog' CONTENTS: (TITLE ITEM...)."
  (cons (if (stringp (car-safe contents)) (car contents) "")
        (let (items)
          (dolist (item (cdr-safe contents) (nreverse items))
            (when (consp item)
              (push (list :label (car item) :enabled t :value (cdr item))
                    items))))))

(defun elate--mouse-position-p (position)
  "Non-nil when POSITION counts as a mouse click for `x-popup-menu'.
Mirrors menu.c: any event (a list headed by a symbol) except a menu,
tab or tool bar one; a dismissed menu then returns nil instead of
quitting."
  (and (consp position)
       (not (consp (car position)))
       (not (memq (car position) '(menu-bar tab-bar tool-bar)))
       (not (eq (car-safe (cdr-safe position)) 'tab-bar))))

(defun elate--await-native-menu (kind spec position)
  "Record the menu SPEC of KIND and wait for an answer; return its value."
  (when elate--in-request
    (error (concat "elate: a native %s opened during an elate request "
                   "(macro-delivered keys/mouse, or eval) cannot be "
                   "answered -- open it with asynchronous delivery: keys "
                   "--events, mouse with delivery events, or send-events")
           kind))
  (when elate--native-menu
    (error "elate: a native %s opened while another one is pending" kind))
  (setq elate--native-menu (list :kind kind :title (car spec)
                                 :items (cdr spec) :position position))
  (unwind-protect
      (let ((deadline (+ (float-time) elate-native-menu-timeout))
            (inhibit-quit nil))
        (while (and (not (plist-member elate--native-menu :answer))
                    (< (float-time) deadline))
          ;; Serve the server connections that will answer, without
          ;; consuming keyboard input.
          (accept-process-output nil 0.05))
        (let ((answer (plist-get elate--native-menu :answer)))
          (cond
           ((and answer (not (eq answer 'dismiss)))
            (plist-get answer :value))
           ;; A dismissed menu: nil for a mouse-invoked menu, else a quit,
           ;; as the real one does.
           ((and (equal kind "menu") (elate--mouse-position-p position)) nil)
           (t (signal 'quit nil)))))
    (setq elate--native-menu nil)))

(defun elate--intercept-x-popup-menu (orig position menu)
  "Around advice for `x-popup-menu': see `elate-intercept-native-menus'."
  (if (or (null position) (not (elate--intercepting-p position)))
      (funcall orig position menu)
    (elate--await-native-menu "menu" (elate--native-menu-spec menu) position)))

(defun elate--intercept-x-popup-dialog (orig position contents &optional header)
  "Around advice for `x-popup-dialog': see `elate-intercept-native-menus'."
  (if (not (elate--intercepting-p position))
      (funcall orig position contents header)
    (elate--await-native-menu "dialog" (elate--native-dialog-spec contents)
                              position)))

(defun elate--intercept-yes-or-no-p (orig prompt &rest args)
  "Around advice for `yes-or-no-p', whose dialog is popped up from C."
  (if (and (use-dialog-box-p) (display-popup-menus-p)
           (elate--intercepting-p))
      (elate--await-native-menu
       "dialog" (elate--native-dialog-spec
                 (list (substitute-command-keys
                        (if (stringp prompt) prompt (format "%s" prompt)))
                       '("Yes" . t) '("No" . nil)))
       last-nonmenu-event)
    (apply orig prompt args)))

(defun elate--intercept-message-box (orig format-string &rest args)
  "Around advice for `message-box', whose dialog is popped up from C."
  (if (and use-dialog-box (display-popup-menus-p) (elate--intercepting-p)
           format-string)
      (let ((text (apply #'format-message format-string args)))
        (elate--await-native-menu
         "dialog" (elate--native-dialog-spec (list text '("OK" . t)))
         last-nonmenu-event)
        text)
    (apply orig format-string args)))

(defun elate--popup-binding-command (binding)
  "A command popping BINDING (a menu keymap or filtered menu-item) via Lisp.
Emacs's key reader pops a menu bound directly to a mouse key from C, past
any advice; the same menu shown through `popup-menu' is interceptable."
  (lambda (event)
    (interactive "e")
    (let ((map (pcase binding
                 (`(menu-item ,_ ,def . ,props)
                  (let ((filter (plist-get props :filter)))
                    (if filter (funcall filter def) def)))
                 (_ binding))))
      (when (keymapp map)
        (popup-menu map event)))))

(defun elate--route-menu-keys ()
  "Route the stock mouse menus Emacs pops from C through `popup-menu'."
  (when (boundp 'context-menu-mode-map)
    (dolist (key '([down-mouse-3] [C-down-mouse-1]))
      (let ((binding (lookup-key context-menu-mode-map key)))
        (when (and binding (not (functionp binding)))
          (define-key context-menu-mode-map key
                      (elate--popup-binding-command binding))))))
  (let ((binding (lookup-key global-map [C-down-mouse-3])))
    (when (and binding (not (functionp binding)))
      (define-key global-map [C-down-mouse-3]
                  (elate--popup-binding-command binding)))))

(defun elate--native-menu-public ()
  "The pending native menu as a reply plist, or nil."
  (when elate--native-menu
    (let ((index -1))
      (list :kind (plist-get elate--native-menu :kind)
            :title (plist-get elate--native-menu :title)
            :items (vconcat
                    (mapcar (lambda (item)
                              (setq index (1+ index))
                              (list :index index
                                    :label (plist-get item :label)
                                    :enabled (if (plist-get item :enabled)
                                                 t :false)))
                            (plist-get elate--native-menu :items)))))))

(defun elate--native-menu-find (item)
  "The pending menu item named by ITEM: an index, or a label (exact, else
the unique item whose last path component matches)."
  (let ((items (plist-get elate--native-menu :items)))
    (cond
     ((integerp item)
      (or (and (>= item 0) (nth item items))
          (error "elate: menu has %d item(s); no index %d" (length items) item)))
     ((stringp item)
      (or (seq-find (lambda (i) (equal (plist-get i :label) item)) items)
          (let ((tail (seq-filter
                       (lambda (i)
                         (string-suffix-p (concat " > " item)
                                          (plist-get i :label)))
                       items)))
            (cond ((= (length tail) 1) (car tail))
                  (tail (error "elate: menu item %S is ambiguous: %s" item
                               (mapconcat (lambda (i) (plist-get i :label))
                                          tail ", ")))))
          (error "elate: no menu item %S; items: %s" item
                 (mapconcat (lambda (i) (plist-get i :label)) items ", "))))
     (t (error "elate: menu item must be an index or a label, got %S" item)))))

(defun elate--rpc-native-menu (action &optional item)
  "Show, choose from, or dismiss the intercepted native menu.
ACTION is \"show\", \"choose\" (ITEM: index or label), or \"dismiss\"."
  (pcase action
    ("show" (list :menu (or (elate--native-menu-public) :null)))
    ((or "choose" "dismiss")
     (unless elate--native-menu
       (error "elate: no native menu or dialog is open"))
     (let ((shown (elate--native-menu-public)))
       (if (equal action "dismiss")
           (setq elate--native-menu
                 (plist-put elate--native-menu :answer 'dismiss))
         (let ((chosen (elate--native-menu-find item)))
           (unless (plist-get chosen :enabled)
             (error "elate: menu item %S is disabled" (plist-get chosen :label)))
           (setq elate--native-menu
                 (plist-put elate--native-menu :answer chosen))
           (setq shown (plist-put shown :chosen (plist-get chosen :label)))))
       (list :menu shown :action action)))
    (_ (error "elate: unknown menu action %S" action))))

(provide 'elate-agent)
;;; elate-agent.el ends here
