import {
  ExtensionHostKind,
  type RegisterLocalProcessExtensionResult,
  registerExtension,
} from '@codingame/monaco-vscode-api/extensions';
import { waitServicesReady } from '@codingame/monaco-vscode-api/lifecycle';
import {
  IMarkdownRendererService,
  initialize as initializeServices,
} from '@codingame/monaco-vscode-api/services';
import {
  Keybinding,
  ScanCodeChord,
} from '@codingame/monaco-vscode-api/vscode/vs/base/common/keybindings';
import type { ScanCode } from '@codingame/monaco-vscode-api/vscode/vs/base/common/keyCodes';
import {
  IMMUTABLE_CODE_TO_KEY_CODE,
  KeyCode,
  ScanCodeUtils,
} from '@codingame/monaco-vscode-api/vscode/vs/base/common/keyCodes';
import { URI } from '@codingame/monaco-vscode-api/vscode/vs/base/common/uri';
import { SyncDescriptor } from '@codingame/monaco-vscode-api/vscode/vs/platform/instantiation/common/descriptors';
import type { IKeyboardEvent } from '@codingame/monaco-vscode-api/vscode/vs/platform/keybinding/common/keybinding';
import { MarkdownRendererService } from '@codingame/monaco-vscode-api/vscode/vs/platform/markdown/browser/markdownRenderer';
import getConfigurationServiceOverride from '@codingame/monaco-vscode-configuration-service-override';
import getExtensionServiceOverride from '@codingame/monaco-vscode-extensions-service-override';
import getFilesServiceOverride, {
  RegisteredFileSystemProvider,
  RegisteredMemoryFile,
  registerFileSystemOverlay,
} from '@codingame/monaco-vscode-files-service-override';
import getKeybindingsServiceOverride from '@codingame/monaco-vscode-keybindings-service-override';
import {
  WindowsKeyboardMapper,
  WindowsNativeResolvedKeybinding,
} from '@codingame/monaco-vscode-keybindings-service-override/vscode/vs/workbench/services/keybinding/common/windowsKeyboardMapper';
import getLanguagesServiceOverride from '@codingame/monaco-vscode-languages-service-override';
import getLogServiceOverride from '@codingame/monaco-vscode-log-service-override';
import getModelServiceOverride from '@codingame/monaco-vscode-model-service-override';
import { whenReady as whenPythonExtensionReady } from '@codingame/monaco-vscode-python-default-extension';
import getTextmateServiceOverride from '@codingame/monaco-vscode-textmate-service-override';
import textmateWorker from '@codingame/monaco-vscode-textmate-service-override/worker?worker';
import { whenReady as whenThemeExtensionReady } from '@codingame/monaco-vscode-theme-defaults-default-extension';
import getThemeServiceOverride from '@codingame/monaco-vscode-theme-service-override';
import editorWorker from 'monaco-editor/esm/vs/editor/editor.worker?worker';
import * as vscode from 'vscode';
import { Result } from 'vsview-shared';

import githubThemeVersion from '../assets/themes/github/VERSION?raw';
import * as config from '../editor/config';
import { GITHUB_THEMES } from '../utils/theme';
import { DiskFileSystemProvider } from './fs';

export { DiskFileSystemProvider } from './fs';
export { findExistingModel } from './models';

// Monaco Environment Setup
self.MonacoEnvironment = {
  getWorker(_moduleId: string, label: string): Worker {
    switch (label) {
      case 'editorWorkerService':
        return new editorWorker();
      case 'TextMateWorker':
        return new textmateWorker();
      default:
        throw new Error(`Unrecognized label ${label}`);
    }
  },
};

// Work around QtWebEngine's WebEventFactory::windowsKeyCodeForKeyEvent,
// which derives KeyboardEvent.keyCode from Qt::Key (assuming a US-QWERTY layout) instead of the native Win32 virtual key
// (e.g. reporting keyCode 186/Semicolon instead of 191/Slash for ':' on French AZERTY),
// while preserving the hardware scan code in KeyboardEvent.code.
const origResolveKeyboardEvent = Object.getOwnPropertyDescriptor(
  WindowsKeyboardMapper.prototype,
  'resolveKeyboardEvent',
)?.value as WindowsKeyboardMapper['resolveKeyboardEvent'] | undefined;
if (origResolveKeyboardEvent) {
  WindowsKeyboardMapper.prototype.resolveKeyboardEvent = function (
    this: WindowsKeyboardMapper,
    keyboardEvent: IKeyboardEvent,
  ): WindowsNativeResolvedKeybinding {
    const base = origResolveKeyboardEvent.call(this, keyboardEvent);
    // oxlint-disable-next-line typescript/no-unsafe-enum-assignment
    const scanCode = ScanCodeUtils.toEnum(keyboardEvent.code) as ScanCode;
    if (IMMUTABLE_CODE_TO_KEY_CODE[scanCode] === KeyCode.DependsOnKbLayout) {
      const [chord] = base.getChords();
      if (chord) {
        const [resolved] = this.resolveKeybinding(
          new Keybinding([
            new ScanCodeChord(chord.ctrlKey, chord.shiftKey, chord.altKey, chord.metaKey, scanCode),
          ]),
        );
        if (resolved instanceof WindowsNativeResolvedKeybinding) {
          return resolved;
        }
      }
    }
    return base;
  };
}

/** Initialize VS Code extension host & services before Monaco creation */
export async function initVscodeServices(): Promise<Result<void>> {
  // Register extension BEFORE services initialization (when !servicesInitialized)
  const extResult = Result.fromThrowable(registerMainExtension);
  if (!extResult.ok) {
    console.error('Failed to register VS Code extension:', extResult.error);
    return extResult;
  }

  // Register Github themes extension
  const githubExtResult = Result.fromThrowable(registerGithubThemesExtension);

  if (!githubExtResult.ok) {
    console.error('Failed to register GitHub theme extension:', githubExtResult.error);
  }
  const githubExtension = githubExtResult.ok ? githubExtResult.value : null;

  // Register memory filesystem files before file service initialization
  const workspaceDirUri = URI.parse('file:///workspace');
  const workspaceFileUri = URI.parse('file:///workspace/workspace.code-workspace');

  const fsProvider = new RegisteredFileSystemProvider(false);
  const mkdirRes = Result.fromThrowable(() => fsProvider.mkdirSync(workspaceDirUri));
  // Ignore error if exists
  if (!mkdirRes.ok) {
    console.info('fsProvider.mkdirSync failed with the error', mkdirRes.error);
  }
  const initialTheme = new URLSearchParams(window.location.search).get('initialTheme')!;

  const fsRegResult = Result.fromThrowable(() => {
    fsProvider.registerFile(
      new RegisteredMemoryFile(
        workspaceFileUri,
        JSON.stringify({
          folders: [{ path: '.' }],
          settings: { 'workbench.colorTheme': initialTheme },
        }),
      ),
    );
    // oxlint-disable-next-line typescript/no-unsafe-enum-assignment
    registerFileSystemOverlay(1, fsProvider);
    // oxlint-disable-next-line typescript/no-unsafe-enum-assignment
    registerFileSystemOverlay(-1, new DiskFileSystemProvider());
  });

  if (!fsRegResult.ok) {
    console.error('Failed to register memory filesystem files:', fsRegResult.error);
    return fsRegResult;
  }

  // Initialize VS Code standalone services
  const initServicesResult = await Result.fromPromise(
    initializeServices(
      {
        ...getLogServiceOverride(),
        ...getConfigurationServiceOverride(),
        ...getModelServiceOverride(),
        ...getExtensionServiceOverride(),
        ...getLanguagesServiceOverride(),
        ...getTextmateServiceOverride(),
        ...getThemeServiceOverride(),
        ...getFilesServiceOverride(),
        ...getKeybindingsServiceOverride(),
        [IMarkdownRendererService.toString()]: new SyncDescriptor(
          MarkdownRendererService,
          [],
          true,
        ),
      },
      document.body,
      {
        workspaceProvider: {
          trusted: true,
          workspace: { workspaceUri: workspaceFileUri },
          async open() {
            return true;
          },
        },
      },
    ),
  );

  if (!initServicesResult.ok) {
    console.error('Failed to initialize VS Code standalone services:', initServicesResult.error);
    return initServicesResult;
  }

  // Wait for all service participants & LocalExtensionHost to complete startup
  const waitResult = await Result.fromPromise(waitServicesReady);
  if (!waitResult.ok) {
    console.error('Failed waiting for VS Code services to be ready:', waitResult.error);
    return waitResult;
  }

  await whenPythonExtensionReady();
  await whenThemeExtensionReady();
  if (githubExtension) {
    await githubExtension.whenReady();
  }

  // Expose defaultApi proxy (vscode.*)
  const defaultApiResult = await Result.fromPromise(() => extResult.value.setAsDefaultApi());
  if (!defaultApiResult.ok) {
    console.error('Failed to set extension as default API:', defaultApiResult.error);
    return defaultApiResult;
  }

  console.debug(
    'VS Code Services & defaultApi fully initialized! (vscode v' + vscode.version + ')',
  );
  return Result.ok(undefined);
}

function registerMainExtension(): RegisterLocalProcessExtensionResult {
  return registerExtension(
    {
      name: 'vsview-editor',
      publisher: 'vsview',
      version: '0',
      engines: { vscode: '*' },
      activationEvents: ['onLanguage:python'],
      main: './extension.js',
      contributes: {
        configuration: {
          title: 'Pyrefly',
          properties: config.PYREFLY_SETTINGS_DEFS,
        },
      },
    },
    ExtensionHostKind.LocalProcess,
  );
}

function registerGithubThemesExtension(): RegisterLocalProcessExtensionResult {
  const ext = registerExtension(
    {
      name: 'github-vscode-theme',
      publisher: 'primer',
      version: githubThemeVersion.trim(),
      engines: { vscode: '*' },
      contributes: {
        themes: GITHUB_THEMES.map((theme) => ({
          id: theme.id,
          label: theme.id,
          uiTheme: theme.kind.uiTheme,
          path: theme.path,
        })),
      },
    },
    ExtensionHostKind.LocalProcess,
  );

  for (const theme of GITHUB_THEMES) {
    ext.registerFileUrl(theme.path, theme.url, 'application/json');
  }
  return ext;
}
