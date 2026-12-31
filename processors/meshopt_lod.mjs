import {readFile, writeFile} from 'node:fs/promises'
import {NodeIO, Primitive, PropertyType} from '@gltf-transform/core'
import {ALL_EXTENSIONS} from '@gltf-transform/extensions'
import {cloneDocument, compactPrimitive, prune, reorder, weld} from '@gltf-transform/functions'
import {MeshoptDecoder, MeshoptEncoder, MeshoptSimplifier} from 'meshoptimizer'

function stream(accessors, count) {
  const stride = accessors.reduce((sum, accessor) => sum + accessor.getElementSize(), 0)
  const data = new Float32Array(stride * count)
  for (let offset = 0, index = 0; index < count; index++) {
    for (const accessor of accessors) {
      const element = accessor.getElement(index, [])
      data.set(element, offset)
      offset += element.length
    }
  }
  return [data, stride]
}

function* primitives(document) {
  for (const mesh of document.getRoot().listMeshes()) yield* mesh.listPrimitives()
}

function prepare(primitive) {
  const accessor = primitive.getIndices()
  const indices = accessor.getArray()
  const clean = new Uint32Array(indices.length)
  let count = 0
  for (let i = 0; i < indices.length; i += 3) {
    const [a, b, c] = [indices[i], indices[i + 1], indices[i + 2]]
    if (a === b || b === c || c === a) continue
    clean[count++] = a
    clean[count++] = b
    clean[count++] = c
  }
  if (!count) throw new Error('Meshopt LOD encountered a primitive without nondegenerate triangles')
  if (count < indices.length) {
    accessor.setArray(clean.subarray(0, count))
    compactPrimitive(primitive)
  }
}

function simplify(primitive, level) {
  const indices = primitive.getIndices()
  const target = Math.max(3, Math.floor(indices.getCount() * level.ratio / 3) * 3)
  if (target >= indices.getCount()) return

  const position = primitive.getAttribute('POSITION')
  const count = position.getCount()
  const [positions] = stream([position], count)
  const semantics = primitive.listSemantics().filter(name => (
    name === 'NORMAL' || name.startsWith('TEXCOORD_') || name.startsWith('COLOR_')
  ))
  const accessors = semantics.map(name => primitive.getAttribute(name))
  const flags = level.lock_border ? ['LockBorder'] : []
  const source = Uint32Array.from(indices.getArray())
  let result
  if (accessors.length) {
    const [attributes, stride] = stream(accessors, count)
    const weights = accessors.flatMap((accessor, i) =>
      Array(accessor.getElementSize()).fill(semantics[i] === 'NORMAL' ? 0.5 : 1))
    result = MeshoptSimplifier.simplifyWithAttributes(
      source, positions, 3, attributes, stride, weights, null, target, level.error, flags)
  } else {
    result = MeshoptSimplifier.simplify(source, positions, 3, target, level.error, flags)
  }
  const [reduced] = result
  // Keep the entire primitive if it would otherwise disappear at this level.
  if (reduced.length && reduced.length < source.length) {
    indices.setArray(reduced)
    compactPrimitive(primitive)
  }
}

const [source, specification] = process.argv.slice(2)
const levels = JSON.parse(specification)
await Promise.all([MeshoptDecoder.ready, MeshoptEncoder.ready, MeshoptSimplifier.ready])
const io = new NodeIO().registerExtensions(ALL_EXTENSIONS)
  .registerDependencies({'meshopt.decoder': MeshoptDecoder})
const document = await io.readBinary(await readFile(source))
if ([...primitives(document)].some(primitive => primitive.getMode() !== Primitive.Mode.TRIANGLES)) {
  throw new Error('Meshopt LOD requires triangle primitives')
}
for (const extension of document.getRoot().listExtensionsUsed()) {
  if (extension.extensionName === 'EXT_meshopt_compression') extension.dispose()
}
// Weld complete vertices so true UV and normal seams remain split.
await document.transform(weld())
for (const primitive of primitives(document)) prepare(primitive)

for (const {output, ...level} of levels) {
  const lod = cloneDocument(document)
  for (const primitive of primitives(lod)) simplify(primitive, level)
  await lod.transform(
    reorder({encoder: MeshoptEncoder, target: 'performance', cleanup: false}),
    prune({propertyTypes: [PropertyType.ACCESSOR], keepAttributes: true, keepSolidTextures: true}),
  )
  await writeFile(output, await io.writeBinary(lod))
}
