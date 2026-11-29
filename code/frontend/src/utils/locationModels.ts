/**
 * The meshes and stills behind the report's "position on the building" views.
 *
 * Module state shared by every `DefectLocationView` on the page, so forty cards
 * share one download. Keyed by the model's id, not its URL: the URL is re-signed
 * on every request, and keying by it made each visit to the report a new
 * download that also kept the previous mesh in memory. At most one mesh is kept
 * (a report shows one model), and `releaseLocationModels()` frees it when the
 * report is left; the stills, small JPEGs, stay so a revisit draws nothing.
 */

import { Texture, type Mesh } from 'three'
import { DRACOLoader } from 'three/examples/jsm/loaders/DRACOLoader.js'
import { GLTFLoader } from 'three/examples/jsm/loaders/GLTFLoader.js'
import type { GLTF } from 'three/examples/jsm/loaders/GLTFLoader.js'

//: Files vendored into the build by `npm run vendor:draco`; the loader fetches
//: the decoder by URL, so the same path the interactive viewer uses.
const DRACO_DECODER_PATH = '/draco/'

/** Parsed meshes by model id - at most one. A failed load is dropped, so a later mount retries. */
const models = new Map<string, Promise<GLTF>>()

/** Stills already drawn, keyed by model + point. */
export const locationSnapshots = new Map<string, string>()

function disposeScene(gltf: GLTF): void {
  gltf.scene.traverse((object) => {
    const mesh = object as Mesh
    mesh.geometry?.dispose()
    const materials = Array.isArray(mesh.material) ? mesh.material : mesh.material ? [mesh.material] : []
    for (const material of materials) {
      for (const value of Object.values(material)) {
        if (value instanceof Texture) value.dispose()
      }
      material.dispose()
    }
  })
}

/** Free every cached mesh (geometry, materials, textures); the stills stay. */
export function releaseLocationModels(): void {
  for (const promise of models.values()) void promise.then(disposeScene, () => undefined)
  models.clear()
}

export function loadLocationModel(modelId: string, url: string): Promise<GLTF> {
  const cached = models.get(modelId)
  if (cached !== undefined) return cached
  // A different model replaces the last one rather than joining it.
  releaseLocationModels()

  const draco = new DRACOLoader()
  draco.setDecoderPath(DRACO_DECODER_PATH)
  const loader = new GLTFLoader()
  loader.setDRACOLoader(draco)

  const promise = loader.loadAsync(url).finally(() => draco.dispose())
  models.set(modelId, promise)
  promise.catch(() => models.delete(modelId))
  return promise
}
