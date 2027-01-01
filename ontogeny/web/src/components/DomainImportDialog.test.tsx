/*
Licensed to the Apache Software Foundation (ASF) under one
or more contributor license agreements.  See the NOTICE file
distributed with this work for additional information
regarding copyright ownership.  The ASF licenses this file
to you under the Apache License, Version 2.0 (the
"License"); you may not use this file except in compliance
with the License.  You may obtain a copy of the License at

  http://www.apache.org/licenses/LICENSE-2.0

Unless required by applicable law or agreed to in writing,
software distributed under the License is distributed on an
"AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY
KIND, either express or implied.  See the License for the
specific language governing permissions and
limitations under the License.
*/
/*
 * Copyright 2026 Apache HugeGraph Authors
 *
 * Licensed under the Apache License, Version 2.0 (the "License");
 * you may not use this file except in compliance with the License.
 * You may obtain a copy of the License at
 *
 *     http://www.apache.org/licenses/LICENSE-2.0
 *
 * Unless required by applicable law or agreed to in writing, software
 * distributed under the License is distributed on an "AS IS" BASIS,
 * WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 * See the License for the specific language governing permissions and
 * limitations under the License.
 */
import { act, fireEvent, screen, waitFor } from '@testing-library/react'
import { describe, expect, it } from 'vitest'
import { buildZip } from '../lib/zip'
import { renderWithProviders } from '../test/render'
import { mockFetch } from '../test/setup'
import { DomainSwitcher } from './DomainSwitcher'

const DOMAINS = {
  domains: [{ name: 'manufacturing', display: 'Mfg', description: '', path: '/tmp/pkg',
              objects: 2, links: 1, actions: 1, active: true }],
  active: 'manufacturing',
}

function fileAt(path: string, content: string): File {
  const f = new File([content], path.split('/').pop() as string, { type: 'text/yaml' })
  // the browser sets this only through a folder picker; tests simulate it
  Object.defineProperty(f, 'webkitRelativePath', { value: path })
  return f
}

const MANIFEST = 'apiVersion: ontogeny/v1\nkind: Ontology\n'

function deferredFileAt(path: string, content: string) {
  const file = fileAt(path, content)
  let resolve!: (bytes: ArrayBuffer) => void
  const pending = new Promise<ArrayBuffer>(done => { resolve = done })
  Object.defineProperty(file, 'arrayBuffer', { value: () => pending })
  return {
    file,
    async finishRead() {
      await act(async () => {
        resolve(new TextEncoder().encode(content).buffer)
        await pending
        await new Promise<void>(r => queueMicrotask(r))
        await new Promise<void>(r => queueMicrotask(r))
      })
    },
  }
}

function selectFolder(...files: File[]) {
  fireEvent.change(screen.getByTestId('domain-folder-input'), { target: { files } })
}

async function openImportTab() {
  await waitFor(() => expect(screen.getByTestId('domain-switcher')).toBeInTheDocument())
  fireEvent.click(screen.getByTestId('domain-switcher'))
  await waitFor(() => expect(screen.getByTestId('domain-create')).toBeInTheDocument())
  fireEvent.click(screen.getByTestId('domain-create'))
  await waitFor(() => expect(screen.getByTestId('domain-mode-import')).toBeInTheDocument())
  fireEvent.click(screen.getByTestId('domain-mode-import'))
  await waitFor(() => expect(screen.getByTestId('domain-folder-input')).toBeInTheDocument())
}

async function renderImportDialog() {
  const { calls } = mockFetch([
    { match: '/auth/me', body: { principal: { id: 'admin' }, dev_auth: true } },
    { match: '/meta/ontology', body: { package: 'manufacturing', objects: {}, links: {}, actions: {}, functions: {} } },
    { match: /\/admin\/domains$/, body: DOMAINS },
    { match: '/admin/domains/import',
      body: { name: 'imported', display: 'Imported', objects: 1, links: 0, actions: 0, active: true } },
  ])
  renderWithProviders(<DomainSwitcher />)
  await openImportTab()

  return async function submitImport() {
    fireEvent.click(screen.getByTestId('domain-create-confirm'))
    const uploaded = () => calls.find(c => c.url.includes('/admin/domains/import'))?.init?.body
    await waitFor(() => expect(uploaded()).toBeInstanceOf(File))
    return uploaded() as File
  }
}

describe('New domain dialog: import a whole folder', () => {
  it.each(['immediate', 'normal'])('packs and uploads the picked folder on %s submit', async (timing) => {
    const { calls } = mockFetch([
      { match: '/auth/me', body: { principal: { id: 'admin' }, dev_auth: true } },
      { match: '/meta/ontology', body: { package: 'manufacturing', objects: {}, links: {}, actions: {}, functions: {} } },
      { match: /\/admin\/domains$/, body: DOMAINS },
      { match: '/admin/domains/import', status: 200,
        body: { name: 'picked-domain', display: 'Picked', objects: 3, links: 2, actions: 1, active: true } },
    ])
    renderWithProviders(<DomainSwitcher />)
    await openImportTab()

    const submit = screen.getByTestId('domain-create-confirm') as HTMLButtonElement
    if (timing === 'immediate') {
      // Click in the first enabled render, before passive effects catch up.
      const observer = new MutationObserver(() => {
        if (submit.disabled) return
        observer.disconnect()
        submit.click()
      })
      observer.observe(submit, { attributes: true, attributeFilter: ['disabled'] })
    }

    fireEvent.change(screen.getByTestId('domain-folder-input'), {
      target: { files: [
        fileAt('picked-domain/ontology.yaml', 'apiVersion: ontogeny/v1\nkind: Ontology\n'),
        fileAt('picked-domain/objects/a.yaml', '# a\n'),
        fileAt('picked-domain/objects/b.yaml', '# b\n'),
      ] },
    })
    if (timing === 'normal') {
      await waitFor(() => expect(screen.getByTestId('domain-zip-name')).toHaveTextContent('picked-domain'))
      fireEvent.click(submit)
    }
    await waitFor(() => {
      const upload = calls.find(c => c.url.includes('/admin/domains/import'))
      expect(upload).toBeTruthy()
    })

    // what left the browser is a REAL zip: signature + the picked files,
    // verified through the same structural reader the zip tests use
    const upload = calls.find(c => c.url.includes('/admin/domains/import'))!
    const sent = upload.init!.body as File
    expect(sent).toBeInstanceOf(File)
    expect(sent.name).toBe('picked-domain.zip')
    const bytes = new Uint8Array(await sent.arrayBuffer())
    expect(bytes[0]).toBe(0x50) // P
    expect(bytes[1]).toBe(0x4b) // K
    const text = new TextDecoder().decode(bytes)
    expect(text).toContain('ontology.yaml')
    expect(text).toContain('objects/a.yaml')
  })

  it('lists the exact problem when the folder has no ontology.yaml', async () => {
    mockFetch([
      { match: '/auth/me', body: { principal: { id: 'admin' }, dev_auth: true } },
      { match: '/meta/ontology', body: { package: 'manufacturing', objects: {}, links: {}, actions: {}, functions: {} } },
      { match: /\/admin\/domains$/, body: DOMAINS },
    ])
    renderWithProviders(<DomainSwitcher />)
    await openImportTab()

    fireEvent.change(screen.getByTestId('domain-folder-input'), {
      target: { files: [fileAt('not-a-domain/readme.md', 'hi')] },
    })
    const problems = await screen.findByTestId('domain-import-problems')
    expect(problems.textContent).toContain('ontology.yaml')
    // the submit stays disabled until a real package is picked
    expect(screen.getByTestId('domain-create-confirm')).toBeDisabled()
  })

  it('shows the server validator issues when the import is refused', async () => {
    mockFetch([
      { match: '/auth/me', body: { principal: { id: 'admin' }, dev_auth: true } },
      { match: '/meta/ontology', body: { package: 'manufacturing', objects: {}, links: {}, actions: {}, functions: {} } },
      { match: /\/admin\/domains$/, body: DOMAINS },
      { match: '/admin/domains/import', status: 400,
        body: { code: 'DOMAIN_INVALID', message: 'package rejected by validator: boom',
                details: { issues: [
                  { code: 'LINK-TARGET', resource: 'LinkType/x', message: 'unknown target type ghost' },
                  { code: 'FN-ENTRY', resource: 'Function/y', message: 'entry must be file.py:fn' },
                ] } } },
    ])
    renderWithProviders(<DomainSwitcher />)
    await openImportTab()

    fireEvent.change(screen.getByTestId('domain-zip-input'), {
      target: { files: [new File([new Uint8Array([0x50, 0x4b])], 'bad.zip', { type: 'application/zip' })] },
    })
    await waitFor(() => expect(screen.getByTestId('domain-zip-name')).toBeInTheDocument())
    fireEvent.click(screen.getByTestId('domain-create-confirm'))

    const err = await screen.findByTestId('domain-import-error')
    expect(err.textContent).toContain('Import failed')
    expect(err.textContent).toContain('LINK-TARGET@LinkType/x')
    expect(err.textContent).toContain('unknown target type ghost')
    expect(err.textContent).toContain('FN-ENTRY@Function/y')
    // the dialog stays open with the details -- the operator can read them
  })

  it('clears the previous folder while reading its replacement', async () => {
    const submitImport = await renderImportDialog()
    selectFolder(fileAt('alpha/ontology.yaml', MANIFEST), fileAt('alpha/objects/alpha.yaml', '# alpha\n'))
    expect(await screen.findByTestId('domain-zip-name')).toHaveTextContent('alpha')
    expect(screen.getByTestId('domain-create-confirm')).toBeEnabled()

    const beta = deferredFileAt('beta/ontology.yaml', MANIFEST)
    selectFolder(beta.file, fileAt('beta/objects/beta.yaml', '# beta\n'))
    expect(screen.queryByTestId('domain-zip-name')).toBeNull()
    expect(screen.getByTestId('domain-create-confirm')).toBeDisabled()

    await beta.finishRead()
    await waitFor(() => expect(screen.getByTestId('domain-zip-name')).toHaveTextContent('beta'))
    expect(screen.getByTestId('domain-create-confirm')).toBeEnabled()
    const sent = await submitImport()
    expect(sent.name).toBe('beta.zip')
    const text = new TextDecoder().decode(await sent.arrayBuffer())
    expect(text).toContain('objects/beta.yaml')
    expect(text).not.toContain('objects/alpha.yaml')
  })

  it('uploads the latest folder when the first read finishes last', async () => {
    const submitImport = await renderImportDialog()
    const slow = deferredFileAt('slow-domain/ontology.yaml', MANIFEST)
    selectFolder(slow.file)
    selectFolder(fileAt('fast-domain/ontology.yaml', MANIFEST))
    expect(await screen.findByTestId('domain-zip-name')).toHaveTextContent('fast-domain')

    await slow.finishRead()
    expect(screen.getByTestId('domain-zip-name')).toHaveTextContent('fast-domain')
    expect(screen.queryByTestId('domain-import-problems')).toBeNull()
    const sent = await submitImport()
    expect(sent.name).toBe('fast-domain.zip')
  })

  it('uploads the picked ZIP even if an earlier folder finishes reading later', async () => {
    const submitImport = await renderImportDialog()
    const stale = deferredFileAt('stale-folder/ontology.yaml', MANIFEST)
    selectFolder(stale.file)
    const zip = buildZip([{ path: 'ontology.yaml', data: new TextEncoder().encode(MANIFEST) }])
    const picked = new File([zip], 'picked.zip', { type: 'application/zip' })
    fireEvent.change(screen.getByTestId('domain-zip-input'), { target: { files: [picked] } })
    expect(await screen.findByTestId('domain-zip-name')).toHaveTextContent('picked.zip')

    await stale.finishRead()
    const summaries = screen.queryAllByTestId('domain-zip-name').map(el => el.textContent)
    expect(summaries).toEqual([expect.stringContaining('picked.zip')])
    expect(screen.queryByTestId('domain-import-problems')).toBeNull()
    const sent = await submitImport()
    expect(sent.name).toBe('picked.zip')
    expect(sent).toBe(picked)
  })

  it('ignores late validation problems after clearing the folder selection', async () => {
    await renderImportDialog()
    const cleared = deferredFileAt('cleared-folder/readme.md', 'no manifest')
    selectFolder(cleared.file)
    selectFolder()

    await cleared.finishRead()
    expect(screen.queryByTestId('domain-zip-name')).toBeNull()
    expect(screen.queryByTestId('domain-import-problems')).toBeNull()
    expect(screen.getByTestId('domain-create-confirm')).toBeDisabled()
  })

  it('ignores a folder read from a previous opening of the dialog', async () => {
    await renderImportDialog()
    const closed = deferredFileAt('closed-folder/ontology.yaml', MANIFEST)
    selectFolder(closed.file)
    fireEvent.click(screen.getByTestId('domain-create-cancel'))
    await waitFor(() => expect(screen.queryByTestId('domain-create-dialog')).toBeNull())
    await openImportTab()

    await closed.finishRead()
    expect(screen.queryByTestId('domain-zip-name')).toBeNull()
    expect(screen.queryByTestId('domain-import-problems')).toBeNull()
    expect(screen.getByTestId('domain-create-confirm')).toBeDisabled()
  })
})
