# dsh-Blender-Amx · Headless Blender Control Engine — English Introduction

## 1. What it is
This is a Blender control plugin for DeepSeek Harness. Through blender_* tools, headless workers, a job ledger and a licensed contract layer, it lets an agent drive Blender in the background.

## 2. Key features
1. Provides 15 blender_* tools for Blender scene and job operations.
2. Runs work through headless workers and records status in a job ledger.
3. Ships adapter, core, skills, tools, locale resources and documentation.
4. Driven from tools or the /amx console; it adds no DSH sidebar UI.

## 3. Requirements and dependencies
The DSH adapter requires Node.js ≥ 20. Blender (bpy) is an optional external host used by the bundled addon/ops; the adapter itself has no third-party npm dependencies.

## 4. Installation
Extract the ZIP into a local plugin directory and enable it through DSH plugin tooling. Ensure the local Blender executable environment is configured. The package version is 2.2.1.

## 5. Usage
Call blender_* tools from a DSH session to submit jobs, or manage them through the /amx console. See README, docs/ and license documentation for parameters, skills and contract details.

## 6. Package and verification
The current release version is **2.2.1**. Release files include `dsh-blender-amx-2.2.1.zip`, a SHA-256 checksum sidecar and build metadata. They are available in the repository’s `releases/` directory and as assets of this version’s GitHub Release. Verify checksums after download.

## 7. Compatibility and limitations
Blender and external execution environments are not bundled. Without a configured Blender installation, headless jobs cannot complete. This update does not change control APIs or behavior.
