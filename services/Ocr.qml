pragma Singleton
pragma ComponentBehavior: Bound

import Quickshell
import Quickshell.Io
import QtQuick

// Region OCR: `grim` freezes the focused output while the overlay is still
// hidden, OcrOverlay lets the user drag a rectangle and scripts/ocr-pipeline.sh
// crops it and reads it with Tesseract. The text is copied with wl-copy and
// shown in a notification. `qs ipc call ocr startOn <screen>` opens it.
Singleton {
    id: root

    readonly property string languages: Quickshell.env("QS_OCR_LANGS") || "rus+est+eng"
    readonly property int minSelection: 8

    // The pipeline lives in a script so it can be tested on its own; the
    // fallback keeps OCR working when the script is missing.
    readonly property string pipelinePath: Quickshell.shellDir + "/scripts/ocr-pipeline.sh"
    property bool pipelineAvailable: true
    readonly property string fallbackScript: "magick \"$1\" -crop \"$2\" +repage "
        + "-colorspace Gray -normalize -resize 175% -bordercolor white -border 20 png:- "
        + "| tesseract stdin stdout -l \"$3\" --psm 6 --oem 1 2>/dev/null"

    readonly property string runtimeDir: {
        const dir = Quickshell.env("XDG_RUNTIME_DIR") || "";
        return dir !== "" ? dir : "/tmp";
    }

    property bool active: false
    property string screen: ""
    property string phase: "idle" // idle | capture | select | ocr
    property string imagePath: ""

    function start(screenName: string): void {
        if (root.active) {
            root.cancel();
            return;
        }

        // The bar panels and the OCR overlay are mutually exclusive.
        LauncherState.shown = false;
        Wallpaper.shown = false;
        Clipboard.shown = false;
        QuickSettings.shown = false;

        if (screenName !== "")
            root.screen = screenName;
        else if (root.screen === "")
            root.screen = Quickshell.screens[0]?.name ?? "";

        if (root.screen === "") {
            root.notify("OCR", "No screen found");
            return;
        }

        root._removeImage();
        root.imagePath = root.runtimeDir + "/quickshell-ocr-" + Date.now() + ".png";
        root.phase = "capture";
        root.active = true;
        captureProc.command = ["grim", "-o", root.screen, root.imagePath];
        captureProc.running = true;
        captureTimeout.restart();
    }

    function cancel(): void {
        if (!root.active)
            return;
        // Set the phase first so late onExited handlers stay quiet.
        root.phase = "idle";
        if (captureProc.running)
            captureProc.running = false;
        if (ocrProc.running)
            ocrProc.running = false;
        if (copyProc.running)
            copyProc.running = false;
        captureTimeout.stop();
        ocrTimeout.stop();
        root._finish();
    }

    // Called by OcrOverlay with the logical selection and the screenshot scale.
    function select(x: real, y: real, w: real, h: real, scaleX: real, scaleY: real): void {
        if (root.phase !== "select" || root.imagePath === "")
            return;

        const px = Math.max(0, Math.round(x * scaleX));
        const py = Math.max(0, Math.round(y * scaleY));
        const pw = Math.max(0, Math.round(w * scaleX));
        const ph = Math.max(0, Math.round(h * scaleY));
        if (pw < root.minSelection || ph < root.minSelection)
            return;

        const geometry = pw + "x" + ph + "+" + px + "+" + py;

        root.phase = "ocr";
        ocrProc._text = "";
        ocrProc._err = "";
        ocrProc.command = root.pipelineAvailable
            ? ["bash", root.pipelinePath, root.imagePath, geometry, root.languages]
            : ["bash", "-c", root.fallbackScript, "sh", root.imagePath, geometry, root.languages];
        ocrProc.running = true;
        ocrTimeout.restart();
    }

    function fail(message: string): void {
        root.notify("OCR", message);
        root.cancel();
    }

    function copy(text: string): void {
        if (copyProc.running)
            copyProc.running = false;
        copyProc._text = text;
        copyProc.command = ["sh", "-c", 'printf %s "$1" | wl-copy', "sh", text];
        copyProc.running = true;
        copyTimeout.restart();
    }

    function notify(title: string, body: string): void {
        const message = body !== "" ? body : title;
        Quickshell.execDetached(["notify-send", "-a", "OCR", "-i", "edit-copy-symbolic", title, message]);
    }

    function preview(text: string): string {
        const lines = text.replace(/\r\n/g, "\n").replace(/\r/g, "\n").replace(/\f/g, "\n").split("\n")
            .map(line => line.trim())
            .filter(line => line !== "");
        const clean = lines.join(" · ");
        return clean.length > 140 ? clean.substring(0, 137) + "..." : clean;
    }

    function _finish(): void {
        root.active = false;
        root.phase = "idle";
        root._removeImage();
    }

    function _removeImage(): void {
        if (root.imagePath === "")
            return;
        Quickshell.execDetached(["rm", "-f", root.imagePath]);
        root.imagePath = "";
    }

    Process {
        id: captureProc

        stderr: StdioCollector {
            onStreamFinished: {
                const message = text.trim();
                if (message !== "")
                    console.warn("OCR grim:", message);
            }
        }

        onExited: (exitCode, exitStatus) => {
            if (root.phase !== "capture")
                return;
            captureTimeout.stop();
            if (exitCode === 0 && root.imagePath !== "") {
                root.phase = "select";
            } else {
                root.notify("OCR", "Could not capture the screen");
                root._finish();
            }
        }
    }

    // Looks for the pipeline script once at startup so OCR can fall back to a
    // plain single-pass recognition when the config is incomplete.
    Process {
        id: pipelineProbe

        command: ["test", "-r", root.pipelinePath]
        running: true

        onExited: (exitCode, exitStatus) => {
            root.pipelineAvailable = exitCode === 0;
            if (!root.pipelineAvailable)
                console.warn("OCR:", root.pipelinePath + " is missing, using the fallback");
        }
    }

    Process {
        id: ocrProc

        property string _text: ""
        property string _err: ""

        stdout: StdioCollector {
            onStreamFinished: ocrProc._text = text
        }

        stderr: StdioCollector {
            onStreamFinished: ocrProc._err = text
        }

        onExited: (exitCode, exitStatus) => {
            if (root.phase !== "ocr")
                return;
            ocrTimeout.stop();

            const text = ocrProc._text.replace(/\r\n/g, "\n").replace(/\r/g, "\n").replace(/\f/g, "\n").replace(/\n+$/, "");
            if (exitCode === 2) {
                root.notify("OCR", "No text found");
                root._finish();
                return;
            }
            if (exitCode !== 0) {
                const err = ocrProc._err.trim();
                if (err !== "")
                    console.warn("OCR pipeline:", err);
                root.notify("OCR", "Text recognition failed");
                root._finish();
                return;
            }
            if (text.trim() === "") {
                root.notify("OCR", "No text found");
                root._finish();
                return;
            }
            root.copy(text);
        }
    }

    Process {
        id: copyProc

        property string _text: ""

        onExited: (exitCode, exitStatus) => {
            if (root.phase !== "ocr")
                return;
            copyTimeout.stop();
            if (exitCode === 0)
                root.notify("OCR", root.preview(copyProc._text));
            else
                root.notify("OCR", "Could not copy the text");
            root._finish();
        }
    }

    Timer {
        id: captureTimeout

        interval: 5000
        onTriggered: {
            if (root.phase !== "capture")
                return;
            root.phase = "idle";
            captureProc.running = false;
            root.notify("OCR", "Could not capture the screen");
            root._finish();
        }
    }

    Timer {
        id: ocrTimeout

        interval: 60000
        onTriggered: {
            if (root.phase !== "ocr")
                return;
            root.phase = "idle";
            ocrProc.running = false;
            root.notify("OCR", "Text recognition timed out");
            root._finish();
        }
    }

    Timer {
        id: copyTimeout

        interval: 5000
        onTriggered: {
            if (root.phase !== "ocr" || !copyProc.running)
                return;
            copyProc.running = false;
            root.notify("OCR", "Could not copy the text");
            root._finish();
        }
    }

    IpcHandler {
        target: "ocr"

        function start(): void { root.start("") }
        function startOn(screenName: string): void { root.start(screenName) }
        function cancel(): void { root.cancel() }
    }
}
