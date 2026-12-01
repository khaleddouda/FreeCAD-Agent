# FreeCAD-Agent
To reproduce the reference setup, use FreeCAD 1.1.4 (revision 4fd3bf320), Codex CLI 0.166.0, and Python 3.15.2 for the bridge. The workbench uses Python 3.11.14, which is bundled with this FreeCAD build. The npm-based installation on the reference machine uses Node.js 26.13.0 and npm 11.20.0. These are the versions used on the reference machine.
1. Copy the module
Install FreeCAD and launch it once. Close FreeCAD, extract the ZIP archive, and copy the entire AIMechanicalEngineer folder into %APPDATA%\FreeCAD\v1-1\Mod\. Create the Mod folder if necessary. Check that InitGui.py is at the following path, with no second AIMechanicalEngineer folder nested inside the first.
%APPDATA%\FreeCAD\v1-1\Mod\AIMechanicalEngineer\InitGui.py
2. Install Python and Codex
Install the version of Python that will run the MCP bridge and note the absolute path to its python.exe. The bridge uses the Python standard library. If you are reproducing the npm-based installation, install Node.js with npm, then open a new PowerShell session.
npm.cmd install -g @openai/codex@0.166.0
codex.cmd --version
codex.cmd login
codex.cmd login status
Sign in again with your ChatGPT account. Check that the Node.js directory and your user account’s npm directory are both in the PATH that FreeCAD can access.

Official Codex CLI documentation
3. Update the two MCP paths
Open %USERPROFILE%\.codex\config.toml, or %CODEX_HOME%\config.toml if CODEX_HOME is set. Copy the configuration block from config.freecad_local.exemple.toml into this file. If the [mcp_servers.freecad_local] block already exists, update it in place.
- Set command to the absolute path to the python.exe you installed for the bridge. On the reference machine, this path is C:\Python315\python.exe.
- Set args to contain the absolute path to freecad_mcp_bridge.py on the new PC. Replace VOTRE_COMPTE with your account name and adjust the folder path if necessary. To get the path in PowerShell, run the following command. Paste the resulting path into the TOML file, keeping the single quotes around it.
Join-Path $env:APPDATA 'FreeCAD\v1-1\Mod\AIMechanicalEngineer\freecad_mcp_bridge.py'
Run codex.cmd mcp list and check that freecad_local appears. This confirms that Codex can see the saved configuration. The test in the next section checks the connection to FreeCAD.

Official MCP documentation
4. Test in read-only mode
1. Launch FreeCAD and select the AI Mechanical Engineer workbench. Keep FreeCAD open. The workbench creates its own connection.json in %APPDATA%\FreeCAD\AI_Mechanical_Engineer. Leave the old connection files and credentials on the source machine.
2. Click Check connection (Vérifier la connexion) to verify Codex authentication. Open a FreeCAD document and leave Allow document changes (Autoriser les modifications du document) unchecked.
3. Send this prompt: “Use freecad_local to report the name of the active document and the number of objects it contains.” Check that the result matches the open document.
If the workbench is missing, check the path to InitGui.py and restart FreeCAD. If FreeCAD cannot find Codex, run Get-Command codex.cmd and Get-Command node.exe in PowerShell, then restart FreeCAD. If the bridge does not respond, check both paths in the TOML file and start a new Codex session from the active workbench.
