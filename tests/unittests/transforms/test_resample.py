import numpy as np
import pytest
import SimpleITK as sitk

from imgtools.transforms.functional import resample


def create_noise_image(spacing: tuple[float, float, float]) -> sitk.Image:
    noise = np.random.default_rng(0).normal(0, 100, (32, 32, 32))
    image = sitk.GetImageFromArray(noise.astype(np.float32))
    image.SetSpacing(spacing)
    return image


def resampled_std(image: sitk.Image, spacing: list[float], **kwargs) -> float:
    return float(
        sitk.GetArrayFromImage(resample(image, spacing, **kwargs)).std()
    )


def test_anti_alias_smooths_when_downsampling() -> None:
    image = create_noise_image((1.0, 1.0, 1.0))

    assert resampled_std(image, [4.0] * 3, anti_alias=False) > 80
    assert resampled_std(image, [4.0] * 3, anti_alias=True) < 20


def test_anti_alias_does_not_depend_on_spacing_unit() -> None:
    small = create_noise_image((0.5, 0.5, 2.0))
    large = create_noise_image((5.0, 5.0, 20.0))

    np.testing.assert_allclose(
        sitk.GetArrayFromImage(resample(small, [2.0, 2.0, 4.0])),
        sitk.GetArrayFromImage(resample(large, [20.0, 20.0, 40.0])),
        atol=1e-2,
    )


@pytest.mark.parametrize("spacing", [[1.0, 1.0, 1.0], [0.5, 0.5, 0.5]])
def test_anti_alias_only_when_downsampling(spacing: list[float]) -> None:
    image = create_noise_image((1.0, 1.0, 1.0))

    np.testing.assert_array_equal(
        sitk.GetArrayFromImage(resample(image, spacing, anti_alias=True)),
        sitk.GetArrayFromImage(resample(image, spacing, anti_alias=False)),
    )
