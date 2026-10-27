Add the MASKED_USE ebuild variable, in the experimental EAPI "10-pre".

It masks USE flags depending on the state of other USE flags, so that for
example the python targets of a package whose python support is optional
do not cause rebuilds, or prevent the use of binary packages, while that
support is disabled. See ebuild(5). In its output, emerge shows these
flags in a separate MASKED_USE variable, along with the flags that mask
them.
