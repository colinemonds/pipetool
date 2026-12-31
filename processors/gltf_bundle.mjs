import {readFile, writeFile} from 'node:fs/promises'
import {Document, NodeIO} from '@gltf-transform/core'
import {ALL_EXTENSIONS} from '@gltf-transform/extensions'
import {mergeDocuments, unpartition} from '@gltf-transform/functions'
import {MeshoptDecoder} from 'meshoptimizer'

const [output, specification] = process.argv.slice(2)
await MeshoptDecoder.ready
const io = new NodeIO().registerExtensions(ALL_EXTENSIONS)
  .registerDependencies({'meshopt.decoder': MeshoptDecoder})
const bundle = new Document()
const scene = bundle.createScene('Parts')
bundle.getRoot().setDefaultScene(scene)
for (const [name, path] of Object.entries(JSON.parse(specification)).sort()) {
  const source = await io.readBinary(await readFile(path))
  const root = source.getRoot()
  const sourceScene = root.getDefaultScene() || root.listScenes()[0]
  if (!sourceScene) throw new Error(`Missing scene in ${name}`)
  for (const extension of root.listExtensionsUsed()) {
    if (extension.extensionName === 'EXT_meshopt_compression') extension.dispose()
  }
  const copies = mergeDocuments(bundle, source)
  const part = bundle.createNode(name)
  scene.addChild(part)
  for (const child of sourceScene.listChildren()) part.addChild(copies.get(child))
  for (const original of root.listScenes()) copies.get(original).dispose()
}
await bundle.transform(unpartition())
await writeFile(output, await io.writeBinary(bundle))
